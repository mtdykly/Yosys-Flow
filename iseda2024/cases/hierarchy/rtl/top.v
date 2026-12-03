module top(input clk, rst, input [7:0] a, b, output reg [7:0] q);
  wire [7:0] lhs, rhs;
  pair first(a, b, lhs);
  pair second({b[3:0], a[3:0]}, a, rhs);
  always @(posedge clk)
    if (rst) q <= 0;
    else q <= lhs ^ rhs;
endmodule
