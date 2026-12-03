import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from partition import partition
from verify import verify


class Flow(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="iseda test ")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.work = self.root / "work"

    def put(self, name, text):
        path = self.root / name
        path.write_text(text)
        return path

    def run_mode(self, mode, files, *opts, ok=True):
        args = [str(BASE / "build/topoflow"), mode, "--work", str(self.work),
                "--top", "top", *opts, *map(str, files)]
        p = subprocess.run(args, text=True, capture_output=True)
        if not ok:
            self.assertNotEqual(p.returncode, 0, p.stdout)
            return p.stderr
        self.assertEqual(p.returncode, 0, p.stderr)
        result = (self.work / ("full" if mode == "fs" else "current")).resolve()
        return result, json.loads((result / "report.json").read_text())

    def equivalence(self, mode, files, *opts):
        result, row = self.run_mode(mode, files, *opts)
        full, _ = self.run_mode("fs", files, *opts)
        self.assertEqual(verify(full / "netlist.v", result / "netlist.v", "top",
                                result / "verify"), "PASS")
        return result, row

    def test_file_granularity_black_boxes_and_binary_reuse(self):
        leaf = self.put("inner.v", """
module leaf(input [3:0] a,b, output [3:0] y); assign y = a ^ b; endmodule
module pair(input [3:0] a,b, output [3:0] y);
  wire [3:0] t; leaf left(a,b,t); leaf right(t,a,y);
endmodule
""")
        top = self.put("top.v", """
module top(input [3:0] a,b, output [3:0] y,z);
  pair u(a,b,y); pair v(b,a,z);
endmodule
""")
        files = [leaf, top]
        initial, meta = self.equivalence("is", files)
        self.assertEqual(meta["flatten_order"], [r"\leaf", r"\pair", r"\top"])
        names = {m["module"]: m["link_name"] for m in meta["modules"]}
        objects = {Path(b["file"]): b["object"] for b in meta["blocks"]}
        lib = gzip.decompress((initial / objects[leaf]).read_bytes()).decode()
        self.assertEqual(lib.count("  cell \\" + names[r"\leaf"] + " "), 2)
        self.assertEqual(lib.count("\nmodule "), 2)
        before = (initial / "netlist.v").read_text()
        leaf.write_text(leaf.read_text().replace("a ^ b", "a | b"))
        iteration, row = self.equivalence("iss", files)
        self.assertEqual(row["read_scope"], "changed-files")
        self.assertEqual(row["synthesized_files"], [str(leaf)])
        self.assertTrue(os.path.samefile(initial / objects[top], iteration / objects[top]))
        self.assertNotEqual((iteration / "netlist.v").read_text(), before)
        # The actual observable function changed, so an old cached top-level output must fail.
        with self.assertRaises(RuntimeError):
            verify(initial / "netlist.v", iteration / "netlist.v", "top", self.root / "negative")
        _, row = self.run_mode("iss", files)
        self.assertEqual(row["synthesized_files"], [])
        self.assertEqual(row["read_scope"], "cache")
        t = leaf.stat().st_mtime_ns
        os.utime(leaf, ns=(t, t + 1))
        _, row = self.run_mode("iss", files)
        self.assertEqual(row["synthesized_files"], [str(leaf)])

    def test_parameter_specializations_generate_and_changed_override(self):
        leaf = self.put("leaf.v", """
module lane #(parameter W=2)(input [W-1:0] a, output [W-1:0] y);
  assign y = a + 1'b1;
endmodule
""")
        top = self.put("top.v", """
module top(input [7:0] a, output [7:0] y, output [3:0] z);
  for (genvar i=0; i<2; i=i+1) begin : gen_lane
    lane #(.W(4)) u(a[i*4+:4], y[i*4+:4]);
  end
  lane #(2) other(a, z);
endmodule
""")
        files = [top, leaf]
        _, row = self.equivalence("is", files)
        self.assertEqual(len([n for n in row["flatten_order"] if n.startswith("$paramod")]), 2)
        leaf.write_text(leaf.read_text().replace("+ 1'b1", "- 1'b1"))
        _, row = self.equivalence("iss", files)
        self.assertEqual(row["synthesized_files"], [str(leaf)])
        top.write_text(top.read_text().replace("lane #(2)", "lane #(3)"))
        _, row = self.equivalence("iss", files)
        self.assertCountEqual(row["synthesized_files"], list(map(str, files)))

    def test_first_override_of_a_previously_default_child(self):
        leaf = self.put("leaf.v", """
module leaf #(parameter N=1)(input [3:0] a, output [3:0] y); assign y=a+N; endmodule
""")
        top = self.put("top.v", """
module top(input [3:0] a, output [3:0] y); leaf u(a,y); endmodule
""")
        self.run_mode("is", [leaf, top])
        top.write_text(top.read_text().replace("leaf u(", "leaf #(.N(2)) u("))
        _, row = self.equivalence("iss", [leaf, top])
        self.assertEqual(row["read_scope"], "project")
        self.assertIn(str(leaf), row["synthesized_files"])

    def test_includes_interface_edits_and_failed_publication(self):
        header = self.put("operator.vh", "\x60define OP ^\n")
        leaf = self.put("leaf.v", """
\x60include "operator.vh"
module leaf(input [3:0] a,b, output [3:0] y); assign y = a \x60OP b; endmodule
""")
        top = self.put("top.v", """
module top(input [3:0] a,b, output [3:0] y); leaf u(a,b,y); endmodule
""")
        files = [leaf, top]
        options = ["-I", str(self.root)]
        self.run_mode("is", files, *options)
        header.write_text("\x60define OP &\n")
        _, row = self.equivalence("iss", files, *options)
        self.assertEqual(row["synthesized_files"], [str(leaf)])
        leaf.write_text(leaf.read_text().replace("output [3:0]", "output [1:0]"))
        last, row = self.equivalence("iss", files, *options)
        self.assertCountEqual(row["synthesized_files"], list(map(str, files)))
        top.write_text(top.read_text().replace("leaf u", "missing u"))
        self.run_mode("iss", files, *options, ok=False)
        self.assertEqual(last, (self.work / "current").resolve())
        top.write_text(top.read_text().replace("missing u", "leaf u"))
        self.equivalence("iss", files, *options)

    def test_changed_hierarchy_and_removed_file(self):
        a = self.put("a.v", "module a(input i,output o); assign o=~i; endmodule\n")
        b = self.put("b.v", "module b(input i,output o); assign o=i; endmodule\n")
        top = self.put("top.v", "module top(input i,output o); a u(i,o); endmodule\n")
        self.run_mode("is", [a, top])
        top.write_text(top.read_text().replace("a u", "b u"))
        _, row = self.equivalence("iss", [b, top])
        self.assertEqual(row["flatten_order"], [r"\b", r"\top"])
        self.assertNotIn(str(a), row["sources"])

    def test_include_shadowing_and_concurrent_iterations(self):
        earlier, later = self.root / "early", self.root / "late"
        (earlier / "ops").mkdir(parents=True)
        (later / "ops").mkdir(parents=True)
        (later / "ops/value.vh").write_text("\x60define VALUE 0\n")
        top = self.put("top.v", """
\x60include "ops/value.vh"
module top(input a, output y); assign y=a ^ \x60VALUE; endmodule
""")
        opts = ["-I", str(earlier), "-I", str(later)]
        self.run_mode("is", [top], *opts)
        (earlier / "ops/value.vh").write_text("\x60define VALUE 1\n")
        _, row = self.equivalence("iss", [top], *opts)
        self.assertEqual(row["synthesized_files"], [str(top)])
        self.assertIn(str(earlier / "ops/value.vh"), row["blocks"][0]["inputs_mtime_ns"])
        top.write_text(top.read_text() + "// next revision\n")
        args = [str(BASE / "build/topoflow"), "iss", "--work", str(self.work), "--top", "top",
                *opts, str(top)]
        jobs = [subprocess.Popen(args, text=True, stdout=subprocess.PIPE) for _ in range(2)]
        built = []
        for job in jobs:
            stdout, _ = job.communicate(timeout=30)
            self.assertEqual(job.returncode, 0, stdout)
            report = Path(stdout.strip().split(" ", 1)[1])
            built.append(len(json.loads(report.read_text())["synthesized_files"]))
        self.assertEqual(sorted(built), [0, 1])

    def test_memory_initialization_and_configuration(self):
        init = self.put("data.hex", "3\n7\n")
        mem = self.put("rom.v", """
module rom(input a,output [3:0] y);
  reg [3:0] m[0:1];
  initial $readmemh("data.hex", m);
  assign y = m[a];
endmodule
""")
        top = self.put("top.v", """
module top(input a, output [3:0] y);
  wire [3:0] q; rom u(a,q); assign y = q ^ \x60MASK;
endmodule
""")
        files = [top, mem]
        self.run_mode("is", files, "-D", "MASK=1")
        init.write_text("2\n5\n")
        _, row = self.equivalence("iss", files, "-D", "MASK=1")
        self.assertIn(str(mem), row["synthesized_files"])
        _, row = self.equivalence("iss", files, "-D", "MASK=2")
        self.assertCountEqual(row["synthesized_files"], list(map(str, files)))

    def test_monolithic_partition_matches_original_and_keeps_timestamps(self):
        source = self.put("all.sv", """
\x60define OP ^
// a misleading endmodule in a comment
(* keep_hierarchy = 1 *) module leaf(input a,b, output reg y); always @(*) y=a \x60OP b; endmodule
module pair(input a,b, output y); leaf u(a,b,y); endmodule : pair
module top(input a,b, output y); pair u(a,b,y); endmodule
""")
        parts = self.root / "blocks"
        groups = partition(source, parts, 2)
        blocks = sorted(parts.glob("*.v"))
        gold, _ = self.run_mode("fs", [source])
        gate, _ = self.run_mode("is", blocks)
        verify(gold / "netlist.v", gate / "netlist.v", "top", self.root / "split-proof")
        stamps = [p.stat().st_mtime_ns for p in blocks]
        source.write_text(source.read_text().replace("define OP ^", "define OP &"))
        self.assertEqual(partition(source, parts, 2), groups)
        changed = [block for block,t in zip(blocks,stamps) if block.stat().st_mtime_ns != t]
        self.assertEqual(len(changed), 1)
        _, row = self.equivalence("iss", blocks)
        self.assertEqual(row["synthesized_files"], list(map(str, changed)))

    def test_partition_keeps_relative_rom_image(self):
        self.put("table.hex", "0a\n1b\n")
        source = self.put("rom.sv", """
module table_rom(input a,output [7:0] y);
  reg [7:0] mem[0:1]; initial $readmemh("table.hex",mem); assign y=mem[a];
endmodule
module top(input a,output [7:0] y); table_rom u(a,y); endmodule
""")
        out = self.root / "parts"
        partition(source, out, 2)
        ref, _ = self.run_mode("fs", [source])
        gate, _ = self.run_mode("is", sorted(out.glob("*.v")))
        verify(ref / "netlist.v", gate / "netlist.v", "top", self.root / "proof")

    def test_flat_single_file_creates_real_ports_and_reuses_blocks(self):
        rtl = self.put("flat.sv", """
module top(input [3:0] a,b, input clk, output reg [3:0] q, output [3:0] y);
  wire [3:0] n1,n2,n3,n4,n5;
  assign n1 = a ^ b;
  assign n2 = n1 + b;
  assign n3 = {n2[1:0],n1[3:2]};
  assign n4 = n3 | b;
  assign n5 = n2 ^ n4;
  initial q = 4'h3;
  always @(posedge clk) q <= n5;
  assign y = q ^ n2;
endmodule
""")
        initial, meta = self.equivalence("is", [rtl], "--blocks", "3")
        self.assertEqual(meta["prepartition"]["strategy"], "logic")
        self.assertEqual(len(meta["blocks"]), 4)  # three real submodules and a wiring top
        self.assertEqual(len(next(n for n in meta["modules"] if n["module"] == r"\top")["instances"]), 3)
        rtl.write_text(rtl.read_text().replace("n3 | b", "n3 & b"))
        revised, row = self.equivalence("iss", [rtl])  # use IS's saved count
        self.assertEqual(len(row["synthesized_files"]), 1)
        self.assertEqual(len(row["reused_files"]), 3)
        self.assertIn("block_top.v", [Path(p).name for p in row["reused_files"]])
        for block in row["blocks"]:
            if block["file"] in row["reused_files"]:
                self.assertTrue(os.path.samefile(initial / block["object"], revised / block["object"]))
        self.assertGreater(row["seconds"]["prepartition"], 0)
        self.assertAlmostEqual(row["seconds"]["prepartition"] + row["seconds"]["after_prepartition"],
                               row["seconds"]["total"], places=6)
        _, row = self.run_mode("iss", [rtl])
        self.assertEqual(row["synthesized_files"], [])
        self.assertTrue(row["prepartition"]["cached"])
        # An added consumer changes a cross-block interface; check the delivered circuit again.
        rtl.write_text(rtl.read_text().replace("q ^ n2", "(q ^ n2) | n1"))
        self.equivalence("iss", [rtl])
        with self.assertRaises(RuntimeError):
            verify(initial / "netlist.v", revised / "netlist.v", "top", self.root / "old-vs-new")

    def test_large_flat_input_is_split_by_default_and_layout_survives_size_change(self):
        body = r"""
module top(input \a[0] , input b,c, output y);
  wire n1,n2,n3;
  assign n1 = \a[0]  & b;
  assign n2 = n1 | c;
  assign n3 = b ^ c;
  assign y = n3 & n2;
endmodule
"""
        rtl = self.put("single.v", "/*" + "padding" * 150000 + "*/\n" + body)
        _, base = self.equivalence("is", [rtl])
        self.assertEqual(base["prepartition"]["count"], 2)
        rtl.write_text(body.replace("n3 & n2", "n3 ^ n2"))
        _, rev = self.equivalence("iss", [rtl])
        self.assertEqual(rev["prepartition"]["count"], 2)
        self.assertEqual(len(rev["synthesized_files"]), 1)
        self.assertEqual(len(rev["reused_files"]), 2)

    def test_flat_rom_init_reaches_split_objects(self):
        image = self.put("rom.hex", "03\n0a\n")
        rtl = self.put("rom.sv", """
module top(input a, input [7:0] b, output [7:0] y);
  parameter IMAGE = "rom.hex";
  reg [7:0] mem[0:1]; initial $readmemh(IMAGE, mem);
  wire [7:0] x;
  assign x = mem[a] ^ b;
  assign y = x + 8'h12;
endmodule
""")
        self.equivalence("is", [rtl], "--blocks", "2")
        image.write_text("04\n0b\n")
        _, row = self.equivalence("iss", [rtl])
        self.assertIn(str(image), row["prepartition"]["inputs_mtime_ns"])
        self.assertTrue(row["synthesized_files"])

    def test_combinational_proof_checks_all_port_bits_and_rejects_changes(self):
        gold = self.put("gold.v", "module top(input [2:0] a,b, output [2:0] y); assign y=a&~b; endmodule\n")
        gate = self.put("gate.v", gold.read_text().replace("a,b", "b,a").replace("a&~b", "~(~a|b)"))
        self.assertEqual(verify(gold, gate, "top", self.root / "cec", engine="cec"), "PASS")
        gate.write_text(gate.read_text().replace("~(~a|b)", "~(~b|a)^3'b010"))
        with self.assertRaises(RuntimeError):
            verify(gold, gate, "top", self.root / "bad-cec", engine="cec")

    def test_cut_names_do_not_collide_with_user_wires(self):
        rtl = self.put("reserved.v", """
module top(input a,b,c,d,output z);
  wire x,y,top_iseda_block_000;
  assign y=x&c;
  assign z=y^top_iseda_block_000;
  assign x=a|b;
  assign top_iseda_block_000=d&x;
endmodule
""")
        _, row = self.equivalence("is", [rtl], "--blocks", "2")
        self.assertEqual(len(row["prepartition"]["groups"]), 3)
