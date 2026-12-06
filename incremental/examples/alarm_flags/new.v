module top(input a, b, armed, log_enable, alive_a, alive_b,
           output mismatch, alarm, log_event, healthy);
  assign mismatch = a ^ b;
  assign alarm = mismatch | armed;
  assign log_event = mismatch & log_enable;
  assign healthy = alive_a & alive_b;
endmodule
