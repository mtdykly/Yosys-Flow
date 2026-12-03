module pair(input [7:0] a, b, output [7:0] y);
  wire [3:0] lo, hi;
  lane #(4, 1) left(a[3:0], b[3:0], lo);
  lane #(.W(4), .MASK(6)) right(.a(a[7:4]), .b(b[7:4]), .y(hi));
  mix combine(hi, lo, y[3:0]);
  assign y[7:4] = hi;
endmodule
