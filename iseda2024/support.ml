module Names = Map.Make (String)
module Strings = Set.Make (String)

let ( / ) = Filename.concat
let fail fmt = Printf.ksprintf failwith fmt
let starts prefix text = String.starts_with ~prefix text
let after n s = String.sub s n (String.length s - n)
let key s = Digest.to_hex (Digest.string s)
let unique xs = List.sort_uniq String.compare xs

external mtime_ns : string -> int64 = "topo_mtime_ns"
external now : unit -> float = "topo_monotonic"

let with_in path f =
  let ch = open_in_bin path in
  Fun.protect ~finally:(fun () -> close_in_noerr ch) (fun () -> f ch)

let with_out path f =
  let ch = open_out_bin path in
  Fun.protect ~finally:(fun () -> close_out_noerr ch) (fun () ->
    let result = f ch in flush ch; result)

let read path = with_in path (fun ch -> really_input_string ch (in_channel_length ch))
let write path value = with_out path (fun ch -> output_string ch value)
let lines path = String.split_on_char '\n' (read path)

let rec mkdir path =
  if not (Sys.file_exists path) then begin
    mkdir (Filename.dirname path);
    try Unix.mkdir path 0o755 with Unix.Unix_error (Unix.EEXIST, _, _) -> ()
  end

let in_dir dir f =
  let old = Sys.getcwd () in
  Unix.chdir dir;
  Fun.protect ~finally:(fun () -> Unix.chdir old) f

let run dir name program args =
  let output = dir / (name ^ ".console") in
  let status = in_dir dir (fun () ->
    let fd = Unix.openfile output [Unix.O_WRONLY; Unix.O_CREAT; Unix.O_TRUNC] 0o644 in
    let pid = Fun.protect ~finally:(fun () -> Unix.close fd) (fun () ->
      Unix.create_process program (Array.of_list (program :: args)) Unix.stdin fd fd) in
    snd (Unix.waitpid [] pid)) in
  if status <> Unix.WEXITED 0 then begin
    let msg = read output in
    fail "%s failed (%s)\n%s" name output (after (max 0 (String.length msg - 1800)) msg)
  end

(* Each word is an individual Tcl argument, including paths and Verilog literals. *)
let tcl s =
  "\"" ^ String.concat "" (List.init (String.length s) (fun n ->
    match s.[n] with
    | ('\\' | '"' | '[' | ']' | '$') as c -> "\\" ^ String.make 1 c
    | '\n' -> "\\n" | '\r' -> "\\r" | c -> String.make 1 c)) ^ "\""

let yosys bin dir name ?(deps=false) commands =
  write (dir / (name ^ ".tcl"))
    (String.concat "" (List.map (fun cmd ->
       "yosys " ^ String.concat " " (List.map tcl cmd) ^ "\n") commands));
  let dep_args = if deps then ["-E"; name ^ ".d"] else [] in
  run dir name bin (["-Q"; "-T"; "-q"; "-l"; name ^ ".log"] @ dep_args @ ["-c"; name ^ ".tcl"])

(* Yosys -E escapes whitespace in Make prerequisites. Output names in our scripts
   are relative, generated names and never contain a colon. *)
let dependencies dir name =
  let data = read (dir / (name ^ ".d")) in
  let buf = Buffer.create 100 and paths = ref [] in
  let finish () = if Buffer.length buf > 0 then begin
    let p = Buffer.contents buf in
    let p = if Filename.is_relative p then dir / p else p in
    paths := Unix.realpath p :: !paths; Buffer.clear buf
  end in
  let escaped = ref false in
  String.iter (fun c ->
    if !escaped then (Buffer.add_char buf c; escaped := false)
    else match c with
      | '\\' -> escaped := true | ' ' | '\t' | '\n' | '\r' -> finish ()
      | _ -> Buffer.add_char buf c) (after (String.index data ':' + 1) data);
  finish (); unique !paths

let json s =
  let b = Buffer.create (String.length s + 2) in
  Buffer.add_char b '"';
  String.iter (function
    | '"' -> Buffer.add_string b "\\\"" | '\\' -> Buffer.add_string b "\\\\"
    | '\n' -> Buffer.add_string b "\\n" | '\r' -> Buffer.add_string b "\\r"
    | '\t' -> Buffer.add_string b "\\t"
    | c when Char.code c < 32 -> Printf.bprintf b "\\u%04x" (Char.code c)
    | c -> Buffer.add_char b c) s;
  Buffer.add_char b '"'; Buffer.contents b

let array f xs = "[" ^ String.concat "," (List.map f xs) ^ "]"
let object_ fields =
  "{" ^ String.concat "," (List.map (fun (k,v) -> json k ^ ":" ^ v) fields) ^ "}"
