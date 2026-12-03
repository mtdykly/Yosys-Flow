OCAMLOPT ?= ocamlopt
BUILD := build
BIN := $(BUILD)/topoflow

.PHONY: all test
all: $(BIN)

$(BIN): support.ml rtlil.ml flow.ml clock_stubs.c
	mkdir -p $(BUILD)
	cd $(BUILD) && $(OCAMLOPT) -c ../clock_stubs.c
	cd $(BUILD) && $(OCAMLOPT) -c -o support.cmx ../support.ml
	cd $(BUILD) && $(OCAMLOPT) -c -o rtlil.cmx ../rtlil.ml
	cd $(BUILD) && $(OCAMLOPT) -c -o flow.cmx ../flow.ml
	cd $(BUILD) && $(OCAMLOPT) -o topoflow unix.cmxa clock_stubs.o support.cmx rtlil.cmx flow.cmx

test: $(BIN)
	python3 -m unittest discover -s tests -v
