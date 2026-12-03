open Support

(* Only read declarations emitted by write_rtlil. Processes, connections,
   parameters, memories and signal expressions go back to Yosys verbatim. *)
type modul = { name : string; attrs : string list; body : string list }
type design = { autoidx : int; modules : modul Names.t }

let load path = with_in path (fun ch ->
  let modules = ref Names.empty and attrs = ref [] and autoidx = ref 1 in
  let rec body acc = match input_line ch with
    | "end" -> List.rev acc
    | line -> body (line :: acc)
    | exception End_of_file -> fail "Incomplete RTLIL module in %s" path in
  let rec loop () = match input_line ch with
    | line when starts "module " line ->
        let name = after 7 line in
        let m = {name; attrs = List.rev !attrs; body = body []} in
        modules := Names.add name m !modules; attrs := []; loop ()
    | line when starts "attribute " line -> attrs := line :: !attrs; loop ()
    | line when starts "autoidx " line -> autoidx := int_of_string (after 8 line); loop ()
    | _ -> loop ()
    | exception End_of_file -> {autoidx = !autoidx; modules = !modules} in
  loop ())

let has_attr name m =
  List.exists (starts ("attribute \\" ^ name ^ " ")) m.attrs

let abstract_name m =
  if starts "$abstract" m.name then after 9 m.name else m.name

let definition m =
  if not (starts "$paramod" m.name) then m.name else
  let prefix = "attribute \\hdlname \"" in
  match List.find_opt (starts prefix) m.attrs with
  | Some line ->
      "\\" ^ String.sub line (String.length prefix) (String.length line - String.length prefix - 1)
  | None -> fail "Missing source module for specialization %s" m.name

let cell line =
  if not (starts "  cell " line) then None else
  let i = String.index_from line 7 ' ' in
  Some (String.sub line 7 (i-7), after (i+1) line)

type node = {
  file : string;
  iface : modul;
  instances : (string * string) list; (* instance name, elaborated module type *)
}

let describe owners design stubs =
  Names.mapi (fun name m ->
    let base = definition m in
    let file = match Names.find_opt base owners with
      | Some f -> f | None -> fail "Cannot associate module %s with a source file" name in
    let instances = List.filter_map (fun line -> match cell line with
      | Some (typ, inst) when Names.mem typ stubs.modules -> Some (inst,typ)
      | _ -> None) m.body |> List.sort compare in
    {file; iface = Names.find name stubs.modules; instances}) design.modules

let children node = unique (List.map snd node.instances)

(* A cached black-box interface cannot derive a new variant requested by a
   changed caller. An override left on such a cell needs the full frontend. *)
let unresolved_parameters interfaces m =
  let rec scan in_instance = function
    | [] -> false
    | line :: rest -> match cell line with
      | Some (typ,_) -> scan (Names.mem typ interfaces) rest
      | None when in_instance && starts "    parameter " line -> true
      | None -> scan (in_instance && line <> "  end") rest in
  scan false m.body

let interface node =
  (* Source locations can move after a comment-only edit. They are not ports. *)
  let keep line =
    let line = String.trim line in
    not (List.exists (fun attr -> starts ("attribute \\" ^ attr ^ " ") line)
           ["src"; "top"; "hdlname"; "cells_not_processed"]) in
  List.filter keep (node.iface.attrs @ node.iface.body)

let file_contract nodes file =
  Names.bindings nodes |> List.filter_map (fun (name,n) ->
    if n.file <> file then None else
    Some (name, interface n, n.instances,
          List.map (fun child -> child, interface (Names.find child nodes)) (children n)))

(* Algorithm 1. Multiple instances of B in A form a single dependency B -> A.
   The individual instance cells remain in the netlist and are all expanded. *)
let order nodes =
  let degree = Hashtbl.create 64 and parents = Hashtbl.create 64 and ready = Queue.create () in
  Names.iter (fun parent n ->
    let deps = children n in
    Hashtbl.add degree parent (List.length deps);
    if deps = [] then Queue.add parent ready;
    List.iter (fun child ->
      if not (Names.mem child nodes) then fail "Unresolved module %s in %s" child parent;
      let users = Option.value ~default:[] (Hashtbl.find_opt parents child) in
      Hashtbl.replace parents child (parent :: users)) deps) nodes;
  let result = ref [] in
  while not (Queue.is_empty ready) do
    let child = Queue.take ready in
    result := child :: !result;
    List.iter (fun parent ->
      let left = Hashtbl.find degree parent - 1 in
      Hashtbl.replace degree parent left;
      if left = 0 then Queue.add parent ready)
      (Option.value ~default:[] (Hashtbl.find_opt parents child))
  done;
  if List.length !result <> Names.cardinal nodes then fail "Recursive module instantiation";
  List.rev !result

(* Alias module types only, never instance or wire names. These ordinary Yosys
   identifiers also work for $paramod names containing selection metacharacters. *)
let alias name = "tf_" ^ key name
let impl name = "body_" ^ key name

let output ch m name map_line =
  let line s = output_string ch s; output_char ch '\n' in
  List.iter (fun attr -> if not (starts "attribute \\top " attr) then line attr) m.attrs;
  line ("module " ^ name); List.iter (fun s -> line (map_line s)) m.body; line "end"

let write_input path design nodes names =
  let child_types = names |> List.concat_map (fun name -> children (Names.find name nodes))
                          |> unique in
  with_out path (fun ch ->
    Printf.fprintf ch "autoidx %d\n" design.autoidx;
    List.iter (fun name ->
      output ch (Names.find name nodes).iface ("\\" ^ alias name) Fun.id) child_types;
    List.iter (fun name ->
      output ch (Names.find name design.modules) ("\\" ^ impl name) (fun line ->
        match cell line with
        | Some (typ, inst) when Names.mem typ nodes -> "  cell \\" ^ alias typ ^ " " ^ inst
        | _ -> line)) names)
