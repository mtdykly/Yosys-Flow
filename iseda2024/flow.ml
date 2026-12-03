open Support
open Rtlil

type config = {
  top : string; sources : string list; includes : string list; defines : string list;
  extra_deps : string list; bin : string; version : string; executable : string;
}
type stamps = (string * int64) list
type index = { inputs : stamps; search_dirs : stamps; declarations : string list }
type project = {
  config : config; indices : index Names.t; nodes : node Names.t; external_inputs : stamps;
}

let snapshot paths = List.map (fun p -> p, mtime_ns p) (unique paths)
let unchanged stamps =
  List.for_all (fun (p,t) -> Sys.file_exists p && mtime_ns p = t) stamps
let input_files indices =
  Names.fold (fun _ idx s -> List.fold_left (fun s (p,_) -> Strings.add p s) s idx.inputs)
    indices Strings.empty

let state_header = "ISEDA-2024-v2\n"
let save path state = with_out path (fun ch ->
  output_string ch state_header; Marshal.to_channel ch state [])
let restore path : project = with_in path (fun ch ->
  if really_input_string ch (String.length state_header) <> state_header then
    fail "Incompatible project library %s. Run is to initialize it." path;
  Marshal.from_channel ch)

let read_source cfg ?(defer=true) path =
  ["read_verilog"; "-sv"] @ (if defer then ["-defer"] else [])
  @ List.map ((^) "-I") cfg.includes @ List.map ((^) "-D") cfg.defines @ [path]
let read_sources cfg ?(defer=true) files =
  List.concat_map (fun f -> [["verilog_defines"; "-reset"]; read_source cfg ~defer f]) files

let index cfg dir file =
  let before = mtime_ns file in
  let name = "index-" ^ key file in
  yosys cfg.bin dir name ~deps:true
    [read_source cfg file; ["write_rtlil"; name ^ ".il"]];
  let decls = (load (dir / (name ^ ".il"))).modules |> Names.bindings |> List.map snd in
  let inputs = dependencies dir name |> List.filter (fun p -> not (starts (dir ^ "/") p)) in
  let inputs = snapshot (file :: inputs) in
  if List.assoc file inputs <> before then fail "Source changed during READ: %s" file;
  (* A new header in an earlier -I directory can shadow an old prerequisite
     without changing its mtime. Re-resolve includes when search paths change. *)
  let headers = List.filter (fun (p,_) -> p <> file) inputs in
  let roots = unique (cfg.includes @ List.map (fun (p,_) -> Filename.dirname p) inputs) in
  let rec existing p = if Sys.file_exists p then p else existing (Filename.dirname p) in
  let candidates = List.concat_map (fun (p,_) ->
    let suffixes = List.filter_map (fun root ->
      let prefix = if String.ends_with ~suffix:"/" root then root else root ^ "/" in
      if starts prefix p then Some (after (String.length prefix) p) else None) roots in
    List.concat_map (fun suffix -> List.map (fun root -> existing (Filename.dirname (root / suffix))) roots)
      suffixes) headers in
  {inputs; search_dirs=snapshot candidates; declarations = unique (List.map abstract_name decls)}

let owners indices =
  Names.fold (fun file idx acc ->
    List.fold_left (fun acc name ->
      if Names.mem name acc then fail "Module %s is defined in both %s and %s"
        name (Names.find name acc) file;
      Names.add name file acc) acc idx.declarations) indices Names.empty

let plan cfg dir indices previous dirty force_full =
  let owner = owners indices in
  let elaborate name setup hierarchy =
    yosys cfg.bin dir name ~deps:true (setup @ [hierarchy;
      ["write_rtlil"; name ^ ".il"]; ["blackbox"]; ["write_rtlil"; name ^ "-ports.il"]]);
    let rtl = load (dir / (name ^ ".il")) and stubs = load (dir / (name ^ "-ports.il")) in
    let known = input_files indices in
    let deps = dependencies dir name |> List.filter (fun p ->
      not (starts (dir ^ "/") p || Strings.mem p known)) in
    rtl, stubs, snapshot deps in
  let whole () =
    let rtl,stubs,deps = elaborate "read-project" (read_sources cfg cfg.sources)
      ["hierarchy"; "-simcheck"; "-top"; cfg.top] in
    rtl, describe owner rtl stubs, deps, "project" in
  match previous with
  | Some old when Strings.is_empty dirty && not force_full ->
      {autoidx=1; modules=Names.empty}, old.nodes, old.external_inputs, "cache"
  | Some old when not force_full
      && not (Names.exists (fun name n -> Strings.mem n.file dirty && starts "$paramod" name) old.nodes)
      && Names.equal (fun a b -> a.declarations = b.declarations) old.indices indices ->
      (* A stable boundary using default parameter values can be checked using just the modified
         source files and the saved port declarations of the others. If a new
         interface/edge needs elaboration, let Yosys resolve the complete hierarchy. *)
      let partial () =
        with_out (dir / "unchanged-ports.il") (fun ch -> Names.iter (fun name n ->
          if not (Strings.mem n.file dirty) then output ch n.iface name Fun.id) old.nodes);
        let rtl,stubs,deps = elaborate "read-changed"
          (["read_rtlil"; "unchanged-ports.il"] :: read_sources cfg ~defer:false (Strings.elements dirty))
          ["hierarchy"; "-check"] in
        let bodies = Names.filter (fun name m -> match Names.find_opt (definition m) owner with
          | Some f when Strings.mem f dirty ->
              if has_attr "blackbox" m || has_attr "whitebox" m then fail "Black box %s" name;
              true
          | _ -> false) rtl.modules in
        if Names.exists (fun _ m -> unresolved_parameters stubs.modules m) bodies then
          fail "Changed caller needs parameter elaboration";
        let delta = describe owner {rtl with modules=bodies} stubs in
        let prior = Names.filter (fun _ n -> Strings.mem n.file dirty) old.nodes in
        if not (Names.equal (fun a b -> interface a = interface b && children a = children b)
                  prior delta) then fail "Module boundary or reachability changed";
        let nodes = Names.union (fun _ _ fresh -> Some fresh) old.nodes delta in
        rtl, nodes, List.sort_uniq compare (deps @ old.external_inputs), "changed-files" in
      (try partial () with Failure _ -> whole ())
  | _ -> whole ()

let object_name file = "block-" ^ key file ^ ".il.gz"

let synth_file cfg dir rtl nodes file =
  let names = Names.bindings nodes |> List.filter_map (fun (name,n) ->
    if n.file = file then Some name else None) in
  let name = "synth-" ^ key file in
  write_input (dir / (name ^ ".il")) rtl nodes names;
  let commands = [["read_rtlil"; name ^ ".il"]] @
    (if names = [] then [] else [["synth"]; ["delete"; "=A:blackbox"]] @
      List.map (fun m -> ["rename"; impl m; alias m]) names) in
  yosys cfg.bin dir name (commands @ [["write_rtlil"; object_name file]])

let export = [
  ["delete"; "t:$scopeinfo"];
  ["check"; "-assert"];
  ["tee"; "-q"; "-o"; "stat.json"; "stat"; "-json"];
  ["write_rtlil"; "netlist.il"];
  ["write_verilog"; "-noattr"; "netlist.v"];
]
let clear_hierarchy = [
  ["setattr"; "-mod"; "-unset"; "keep_hierarchy"];
  ["setattr"; "-unset"; "keep_hierarchy"];
]

let link cfg dir nodes topo =
  let top = "\\" ^ cfg.top in
  if not (Names.mem top nodes) then fail "Missing top module %s" cfg.top;
  let flatten = List.filter_map (fun name ->
    if (Names.find name nodes).instances = [] then None else
    Some ["flatten"; "-noscopeinfo"; alias name]) topo in
  let commands = List.map (fun file -> ["read_rtlil"; object_name file]) cfg.sources
    @ clear_hierarchy @ flatten @ [
      ["hierarchy"; "-simcheck"; "-top"; alias top];
      ["select"; "-assert-none"; "t:tf_*"];
      ["rename"; alias top; cfg.top]] @ export in
  yosys cfg.bin dir "link" commands

let fs cfg dir =
  let commands = read_sources cfg cfg.sources @ [
    ["hierarchy"; "-simcheck"; "-top"; cfg.top]] @ clear_hierarchy @ [
    ["synth"; "-flatten"; "-top"; cfg.top]] @ export in
  yosys cfg.bin dir "full" ~deps:true commands

let report cfg mode read_scope built reused topo nodes times indices preparation =
  let block file =
    let stamps = match Names.find_opt file indices with Some i -> i.inputs | None -> [] in
    object_ ["file",json file; "object",json (object_name file);
             "inputs_mtime_ns",object_ (List.map (fun (p,t) -> p, Int64.to_string t) stamps)] in
  let node (name,n) = object_ [
    "module",json name; "file",json n.file; "link_name",json (alias name);
    "instances",object_ (List.map (fun (inst,typ) -> inst,json typ) n.instances)] in
  object_ ["mode",json mode; "top",json cfg.top; "yosys",json cfg.version;
    "prepartition",preparation;
    "sources",array json cfg.sources; "include_dirs",array json cfg.includes;
    "defines",array json cfg.defines; "extra_deps",array json cfg.extra_deps;
    "read_scope",json read_scope; "synthesized_files",array json built; "reused_files",array json reused;
    "blocks",array block (if mode="FS" then [] else cfg.sources);
    "modules",array node (Names.bindings nodes); "flatten_order",array json topo;
    "seconds",object_ (List.map (fun (label,t) -> label,Printf.sprintf "%.9f" t) times)]

let incremental cfg mode dir old_dir start prep_seconds preparation =
  let old = if mode = "IS" then None else Some (restore (old_dir / "state.bin")) in
  let same_settings a b = {a with sources=b.sources} = b in
  let compatible = match old with Some s -> same_settings s.config cfg | None -> false in
  let external_ok = match old with Some s -> unchanged s.external_inputs | None -> false in
  let prior_index file = Option.bind old (fun s -> Names.find_opt file s.indices) in
  let dirty = ref Strings.empty in
  let indices = List.fold_left (fun map file ->
    let idx = match prior_index file with
      | Some idx when compatible && external_ok && unchanged idx.inputs
                      && Sys.file_exists (old_dir / object_name file) ->
          if unchanged idx.search_dirs then idx else begin
            let fresh = index cfg dir file in
            if fresh.inputs <> idx.inputs then dirty := Strings.add file !dirty;
            fresh
          end
      | _ -> dirty := Strings.add file !dirty; index cfg dir file in
    Names.add file idx map) Names.empty cfg.sources in
  let force = not (compatible && external_ok) ||
    (match old with Some s -> s.config.sources <> cfg.sources | None -> true) in
  let rtl,nodes,deps,scope = plan cfg dir indices old !dirty force in
  let deps = List.sort_uniq compare (deps @ snapshot cfg.extra_deps) in
  let topo = order nodes in
  let planned = now () in
  let built,reused = cfg.sources |> List.partition (fun file ->
    Strings.mem file !dirty || match old with None -> true | Some s ->
    scope = "project" && file_contract s.nodes file <> file_contract nodes file) in
  List.iter (synth_file cfg dir rtl nodes) built;
  List.iter (fun file -> Unix.link (old_dir / object_name file) (dir / object_name file)) reused;
  let synthesized = now () in
  link cfg dir nodes topo;
  if not (Names.for_all (fun _ i -> unchanged i.inputs) indices && unchanged deps) then
    fail "An input changed during synthesis; retry with stable files";
  save (dir / "state.bin") {config=cfg; indices; nodes; external_inputs=deps};
  let done_ = now () in
  report cfg mode scope built reused topo nodes
    ["prepartition",prep_seconds; "read",planned-.start-.prep_seconds;
     "local_synthesis",synthesized-.planned; "link_write",done_-.synthesized;
     "after_prepartition",done_-.start-.prep_seconds; "total",done_-.start] indices preparation

let prepare cfg mode requested work dir =
  let count_file = work / "current" / "partition-count" in
  let count = match cfg.sources, requested with
    | _, Some n when n < 1 -> fail "--blocks must be positive"
    | [_], Some n -> n
    | _, Some n when n > 1 -> fail "--blocks expects a single input source"
    | [_], None when mode = "ISS" && Sys.file_exists count_file ->
        int_of_string (String.trim (read count_file))
    | [file], None ->
        let target = 1024 * 1024 in
        let bytes = (Unix.stat file).st_size in
        max 1 Stdlib.((bytes + target - 1) / target)
    | _ -> 1 in
  write (dir / "partition-count") (string_of_int count ^ "\n");
  if count = 1 then cfg, "null", 0., [] else begin
    let start = now () in
    let script = Filename.dirname (Filename.dirname (Unix.realpath Sys.executable_name)) / "partition.py" in
    let opts flag values = List.concat_map (fun s -> [flag; s]) values in
    let list = dir / "partition.sources" in
    run dir "prepartition" "python3"
      ([script; List.hd cfg.sources; "--blocks"; string_of_int count; "--top"; cfg.top;
        "--yosys"; cfg.bin; "--out"; work / ("partition-" ^ string_of_int count); "--list"; list]
       @ opts "-I" cfg.includes @ opts "-D" cfg.defines @ opts "--dep" cfg.extra_deps);
    let nonempty path = lines path |> List.filter ((<>) "") in
    let sources = nonempty list in
    let deps = nonempty (dir / "partition.deps") |> List.map (fun line ->
      let i = String.index line ' ' in
      after (i+1) line, Int64.of_string (String.sub line 0 i)) in
    {cfg with sources}, String.trim (read (dir / "partition.json")), now () -. start, deps
  end

let build mode cfg work requested =
  mkdir work;
  let work = Unix.realpath work in
  let fd = Unix.openfile (work / "lock") [Unix.O_RDWR; Unix.O_CREAT; Unix.O_CLOEXEC] 0o644 in
  Fun.protect ~finally:(fun () -> Unix.close fd) (fun () ->
    Unix.lockf fd Unix.F_LOCK 0;
    let pointer = if mode = "FS" then "full" else "current" in
    if mode = "ISS" && not (Sys.file_exists (work / "current" / "state.bin")) then
      fail "ISS requires an initial is run in %s" work;
    let gen = Printf.sprintf "run-%s-%.0f-%d" mode (Unix.gettimeofday () *. 1e6) (Unix.getpid ()) in
    let dir = work / gen in Unix.mkdir dir 0o755;
    let start = now () in
    run dir "version" cfg.bin ["-V"];
    let cfg = {cfg with version=String.trim (read (dir / "version.console"))} in
    let result = if mode = "FS" then begin
      fs cfg dir;
      report cfg mode "project" cfg.sources [] [] Names.empty ["total",now () -. start] Names.empty "null"
    end else begin
      let before = snapshot (cfg.sources @ cfg.extra_deps) in
      let cfg, preparation, elapsed, deps = prepare cfg mode requested work dir in
      let result = incremental cfg mode dir (work / "current") start elapsed preparation in
      if not (unchanged before && unchanged deps) then fail "An original RTL input changed during synthesis; retry";
      result
    end in
    write (dir / "report.json") (result ^ "\n");
    let next = work / (gen ^ ".link") in
    Unix.symlink gen next; Unix.rename next (work / pointer);
    Printf.printf "%s %s\n%!" mode (dir / "report.json"))

let main () =
  let usage = "topoflow fs|is|iss --top MODULE --work DIR [--blocks N] [-I DIR] [-D NAME[=VALUE]] [--dep FILE] RTL..." in
  if Array.length Sys.argv < 2 then fail "%s" usage;
  let mode = String.uppercase_ascii Sys.argv.(1) in
  if not (List.mem mode ["FS"; "IS"; "ISS"]) then fail "%s" usage;
  let top = ref "" and work = ref "" and bin = ref "yosys" in
  let files = ref [] and inc = ref [] and defs = ref [] and deps = ref [] in
  let blocks = ref None in
  let append r s = r := s :: !r in
  Arg.parse_argv ~current:(ref 1) Sys.argv [
    "--top",Arg.Set_string top,"top module"; "--work",Arg.Set_string work,"output and cache directory";
    "--yosys",Arg.Set_string bin,"Yosys executable"; "-I",Arg.String (append inc),"include directory";
    "--blocks",Arg.Int (fun n -> if n < 1 then fail "--blocks must be positive"; blocks := Some n),
       "single-source partition count (default: one block per MiB, fixed on IS)";
    "-D",Arg.String (append defs),"Verilog define"; "--dep",Arg.String (append deps),"additional input file"
  ] (append files) usage;
  if !top = "" || !work = "" || !files = [] then fail "%s" usage;
  let paths xs = List.rev_map Unix.realpath xs in
  let sources = paths !files in
  if List.length sources <> List.length (unique sources) then fail "Duplicate source file";
  let bin = if String.contains !bin '/' then Unix.realpath !bin else !bin in
  let cfg = {top = !top; sources; includes=paths !inc; defines=List.rev !defs;
    extra_deps=paths !deps; bin; version=""; executable=Digest.to_hex (Digest.file Sys.executable_name)} in
  build mode cfg !work !blocks

let () = try main () with
  | Failure msg | Sys_error msg | Arg.Bad msg -> Printf.eprintf "%s\n%!" msg; exit 1
  | Unix.Unix_error (err,call,arg) ->
      Printf.eprintf "%s(%s): %s\n%!" call arg (Unix.error_message err); exit 1
  | Arg.Help msg -> print_string msg
