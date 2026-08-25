#!/usr/bin/env julia
using Grail

length(ARGS) == 3 || error(
    "usage: grail_map.jl <design_top.json> <garnet.fabric.json> <mapping.json>",
)

design_top, fabric_path, mapping_path = abspath.(ARGS)
dfg = import_coreir_dfg(design_top)
cgra = load_fabric(fabric_path)
result = map_cgra(
    Mapper(:anneal; name="aha-grail"),
    cgra,
    dfg,
    1;
    ii_range=1:1,
)
result.status === :success || error(
    "Grail failed to map $(design_top) to static Garnet at II 1: $(result.status)",
)
write_mapping(emit_mapping(result.mapping), mapping_path)
