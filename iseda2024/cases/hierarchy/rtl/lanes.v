module lane #(parameter W = 4, parameter MASK = 1)
  (input [W-1:0] a, input [W-1:0] b, output [W-1:0] y);
  assign y = (a + b) ^ MASK;
endmodule

module mix(input [3:0] a, b, output [3:0] y);
  assign y = a ^ b;
endmodule
