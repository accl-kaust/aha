import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from aha.util.grail_flow import (
    assemble_deployment,
    capture_source_deployment,
    run_grail_flow,
    write_aha_collateral,
)
from aha.util.pnr import build_garnet_map_args, build_pnr_command


class FakeMappingPackage:
    def __init__(self, io=(), decisions=()):
        self.io = tuple(io)
        self.decisions = tuple(decisions)


class GrailFlowTests(unittest.TestCase):
    def _arguments(self, root):
        bin_dir = root / "apps" / "pointwise" / "bin"
        bin_dir.mkdir(parents=True)
        return SimpleNamespace(
            app=str(bin_dir / "design_top.json"),
            input=str(bin_dir / "input.raw"),
            output=str(bin_dir / "pointwise.bs"),
            gold=str(bin_dir / "gold.raw"),
            glb_tile_mem_size=128,
        )
    @staticmethod
    def _garnet(interfaces=()):
        return SimpleNamespace(
            interconnect=SimpleNamespace(interface=lambda: set(interfaces))
        )


    def test_mapper_selection_keeps_archipelago_and_adds_grail(self):
        common = ["--input-app", "/apps/pointwise/bin/design_top.json"]
        current = SimpleNamespace(mapper="archipelago")
        self.assertEqual(
            build_pnr_command(current, common, ["--compact"]),
            [sys.executable, "garnet.py", *common, "--compact"],
        )

        grail = SimpleNamespace(
            mapper="grail",
            aha_dir=Path("/aha"),
            grail_julia="/opt/julia/bin/julia",
            grail_project=Path("/opt/Grail.jl"),
        )
        self.assertEqual(
            build_pnr_command(grail, common, []),
            [
                sys.executable,
                "/aha/aha/util/grail_pnr.py",
                "--julia",
                "/opt/julia/bin/julia",
                "--project",
                "/opt/Grail.jl",
                "--driver",
                "/aha/aha/util/grail_map.jl",
                "--",
                *common,
            ],
        )
        grail.grail_project = None
        self.assertEqual(
            build_pnr_command(grail, common, []),
            [
                sys.executable,
                "/aha/aha/util/grail_pnr.py",
                "--julia",
                "/opt/julia/bin/julia",
                "--project",
                "/aha/grail",
                "--driver",
                "/aha/aha/util/grail_map.jl",
                "--",
                *common,
            ],
        )
        with self.assertRaisesRegex(ValueError, "--end-to-end"):
            build_pnr_command(grail, common, ["--end-to-end"])




    def test_pointwise_application_keeps_existing_collateral_paths(self):
        app_dir = Path("/aha/Halide-to-Hardware/apps/hardware_benchmarks/apps/pointwise")
        self.assertEqual(
            build_garnet_map_args(app_dir, "pointwise", ".raw"),
            [
                "--no-pd",
                "--interconnect-only",
                "--input-app",
                f"{app_dir}/bin/design_top.json",
                "--input-file",
                f"{app_dir}/bin/input.raw",
                "--output-file",
                f"{app_dir}/bin/pointwise.bs",
                "--gold-file",
                f"{app_dir}/bin/gold.raw",
                "--input-broadcast-branch-factor",
                "2",
                "--input-broadcast-max-leaves",
                "4",
            ],
        )

    def test_controller_deployment_is_captured_from_pre_pnr_coreir_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            design_top = Path(directory) / "design_top.json"
            memory_config = {
                "mode": "UB",
                "chain_en": 0,
                "chain_idx": 0,
                "in2agg_0": {"write_data_starting_addr": [4]},
                "sram2tb": {"read_data_starting_addr": [12]},
                "agg2sram": {"mux_write_data_starting_addr": [16]},
            }
            pond_config = {
                "in2regfile": {"write_data_starting_addr": [5]},
                "regfile2out": {"read_data_starting_addr": [9]},
            }
            design_top.write_text(json.dumps({
                "top": "global.DesignTop",
                "namespaces": {
                    "global": {
                        "modules": {
                            "DesignTop": {
                                "instances": {
                                    "mem_a": {
                                        "genref": "cgralib.Mem",
                                        "modargs": {
                                            "config": ["Json", memory_config],
                                            "init": ["Json", [1, 2, 65535]],
                                        },
                                        "metadata": {
                                            "config": memory_config,
                                            "init": [1, 2, 65535],
                                        },
                                    },
                                    "mem_sparse": {
                                        "genref": "cgralib.Mem",
                                        "modargs": {
                                            "config": ["Json", {}],
                                            "init": ["Json", [[0, 3], [7, 65535]]],
                                        },
                                        "metadata": {
                                            "config": {
                                                "init": [[0, 3], [7, 65535]],
                                            },
                                            "init": [[0, 3], [7, 65535]],
                                        },
                                    },
                                    "pond_a": {
                                        "genref": "cgralib.Pond",
                                        "modargs": {"config": ["Json", pond_config]},
                                        "metadata": {"config": pond_config},
                                    },
                                }
                            }
                        }
                    }
                },
            }), encoding="utf-8")

            self.assertEqual(capture_source_deployment(design_top), {
                "mem_a": {
                    "in2agg_0_write_start": 4,
                    "sram2tb_0_read_start": 12,
                    "agg2sram_0_mux_write_start": 16,
                    "init": [1, 2, 65535],
                },
                "mem_sparse": {
                    "init": [[0, 3], [7, 65535]],
                },
                "pond_a": {
                    "in2regfile_0_write_start": 5,
                    "regfile2out_0_read_start": 9,
                },
            })

    def test_deployment_uses_decision_node_to_distinguish_physical_instances(self):
        mapping = FakeMappingPackage(decisions=(
            SimpleNamespace(node="mem_a", instance="core.x1.y1.main"),
            SimpleNamespace(node="mem_b", instance="core.x2.y1.main"),
            SimpleNamespace(node="mem_a", instance="w16.x1.y1.route"),
        ))
        fabric = {
            "instances": [
                {"id": "core.x1.y1.main", "attrs": {"native_kind": "memory"}},
                {"id": "core.x2.y1.main", "attrs": {"native_kind": "memory"}},
                {"id": "w16.x1.y1.route", "attrs": {"native_kind": "route"}},
            ]
        }
        source = {
            "mem_a": {"in2agg_0_write_start": 4},
            "mem_b": {"in2agg_0_write_start": 40},
        }
        self.assertEqual(assemble_deployment(mapping, fabric, source), {
            "mem_a": {"in2agg_0_write_start": 4},
            "mem_b": {"in2agg_0_write_start": 40},
        })
        conflicting = FakeMappingPackage(decisions=(
            SimpleNamespace(node="mem_a", instance="core.x1.y1.main"),
            SimpleNamespace(node="mem_b", instance="core.x1.y1.main"),
        ))
        with self.assertRaisesRegex(ValueError, "assigned to both"):
            assemble_deployment(conflicting, fabric, source)


    def test_live_design_is_captured_before_mapping_and_native_output_is_handed_off(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._arguments(root)
            events = []
            garnet = self._garnet()
            native = object()

            class Bridge:
                def __init__(self, live):
                    self.live = live
                    events.append(("capture", live))

                def write_fabric(self, path):
                    events.append(("fabric", Path(path)))

                def fabric_document(self):
                    return {"instances": []}

                def lower_mapping(self, mapping, *, deployment, compress):
                    events.append(("lower", mapping, deployment, compress))
                    return native

                def write_bitstream(self, path, bitstream, glb_tile_mem_size):
                    events.append(("bitstream", Path(path), bitstream, glb_tile_mem_size))

            def invoke(command):
                events.append(("map", tuple(command)))
            def capture(path):
                events.append(("source", Path(path)))
                return {}


            mapping = FakeMappingPackage()
            result = run_grail_flow(
                garnet,
                args,
                julia="julia",
                project=root / "Grail.jl",
                driver=root / "grail_map.jl",
                bridge_cls=Bridge,
                command_runner=invoke,
                mapping_reader=lambda path: mapping,
                source_deployment_reader=capture,
                total_cycle_reader=lambda path: 7,
            )

            self.assertIs(result, native)
            self.assertIs(events[1][1], garnet)
            self.assertEqual([event[0] for event in events], [
                "source", "capture", "fabric", "map", "lower", "bitstream"
            ])
            self.assertEqual(events[-1][1:], (Path(args.output), native, 128))

    def test_assembled_deployment_reaches_garnet_lowering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._arguments(root)
            source = {
                "mem_a": {
                    "in2agg_0_write_start": 4,
                    "tb2out_0_read_start": 12,
                    "agg2sram_0_mux_write_start": 16,
                    "init": [1, 2, 65535],
                }
            }
            mapping = FakeMappingPackage(
                io=(SimpleNamespace(
                    node="input_node",
                    instance="io.x0.y0.input",
                    direction="input",
                    time=0,
                ),),
                decisions=(
                    SimpleNamespace(node="mem_a", instance="core.x2.y3.main"),
                ),
            )
            seen = {}

            class Bridge:
                def __init__(self, live):
                    pass

                def write_fabric(self, path):
                    pass

                def fabric_document(self):
                    return {
                        "instances": [
                            {
                                "id": "core.x2.y3.main",
                                "attrs": {"native_kind": "memory"},
                            },
                            {
                                "id": "io.x0.y0.input",
                                "attrs": {
                                    "native_kind": "io",
                                    "native_width": 16,
                                    "x": 0,
                                    "y": 0,
                                    "direction": "input",
                                },
                            },
                        ]
                    }

                def lower_mapping(self, mapping, *, deployment, compress):
                    seen["deployment"] = deployment
                    return ()

                def write_bitstream(self, path, native, glb_tile_mem_size):
                    pass

            with patch.dict("os.environ", {"DENSE_READY_VALID": "1"}):
                run_grail_flow(
                    self._garnet({"glb2io_16_X00_Y00"}),
                    args,
                    julia="julia",
                    project=root / "Grail.jl",
                    driver=root / "grail_map.jl",
                    bridge_cls=Bridge,
                    command_runner=lambda command: None,
                    mapping_reader=lambda path: mapping,
                    source_deployment_reader=lambda path: source,
                    total_cycle_reader=lambda path: 1,
                )
            self.assertEqual(seen["deployment"], {
                "mem_a": source["mem_a"],
                "input_node": {"ready_valid_mode": 1},
            })

    def test_mapper_failure_propagates_without_native_lowering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._arguments(root)
            lowered = []

            class Bridge:
                def __init__(self, live):
                    pass

                def write_fabric(self, path):
                    pass

                def fabric_document(self):
                    return {"instances": []}

                def lower_mapping(self, *args, **kwargs):
                    lowered.append(True)

            failure = subprocess.CalledProcessError(9, ["julia"])
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                run_grail_flow(
                    self._garnet(),
                    args,
                    julia="julia",
                    project=root / "Grail.jl",
                    driver=root / "grail_map.jl",
                    source_deployment_reader=lambda path: {},
                    bridge_cls=Bridge,
                    command_runner=lambda command: (_ for _ in ()).throw(failure),
                    mapping_reader=lambda path: FakeMappingPackage(),
                    total_cycle_reader=lambda path: 1,
                )
            self.assertIs(raised.exception, failure)
            self.assertEqual(lowered, [])

    def test_native_lowering_failure_propagates_without_writing_bitstream(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._arguments(root)
            written = []
            failure = RuntimeError("strict package rejection")

            class Bridge:
                def __init__(self, live):
                    pass

                def write_fabric(self, path):
                    pass

                def fabric_document(self):
                    return {"instances": []}

                def lower_mapping(self, *args, **kwargs):
                    raise failure

                def write_bitstream(self, *args):
                    written.append(args)

            with self.assertRaises(RuntimeError) as raised:
                run_grail_flow(
                    self._garnet(),
                    args,
                    julia="julia",
                    project=root / "Grail.jl",
                    driver=root / "grail_map.jl",
                    source_deployment_reader=lambda path: {},
                    bridge_cls=Bridge,
                    command_runner=lambda command: None,
                    mapping_reader=lambda path: FakeMappingPackage(),
                    total_cycle_reader=lambda path: 1,
                )
            self.assertIs(raised.exception, failure)
            self.assertEqual(written, [])

    def test_bitstream_metadata_and_io_placement_feed_existing_pointwise_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._arguments(root)
            package = FakeMappingPackage(
                (
                    SimpleNamespace(node="io16in_input_clkwrk", instance="input", direction="input", time=0),
                    SimpleNamespace(node="io1_in_en_clkwrk", instance="enable", direction="input", time=0),
                    SimpleNamespace(node="io16_output_clkwrk", instance="output", direction="output", time=0),
                    SimpleNamespace(node="io1_output_write_valid_clkwrk", instance="valid", direction="output", time=0),
                )
            )
            fabric = {
                "instances": [
                    {"id": "input", "attrs": {"native_kind": "io", "direction": "input", "native_width": 17, "x": 1, "y": 0}},
                    {"id": "enable", "attrs": {"native_kind": "io", "direction": "input", "native_width": 1, "x": 2, "y": 0}},
                    {"id": "output", "attrs": {"native_kind": "io", "direction": "output", "native_width": 17, "x": 3, "y": 0}},
                    {"id": "valid", "attrs": {"native_kind": "io", "direction": "output", "native_width": 1, "x": 4, "y": 0}},
                ]
            }
            interfaces = {
                "glb2io_17_X01_Y00",
                "glb2io_1_X02_Y00",
                "io2glb_17_X03_Y00",
                "io2glb_1_X04_Y00",
            }

            write_aha_collateral(args, package, fabric, interfaces, total_cycle=42)

            config = json.loads(Path(f"{args.output}.json").read_text(encoding="utf-8"))
            self.assertEqual(config, {
                "input_filename": args.input,
                "bitstream": args.output,
                "gold_filename": args.gold,
                "output_port_name": ["io2glb_17_X03_Y00"],
                "input_port_name": ["glb2io_17_X01_Y00"],
                "valid_port_name": "io2glb_1_X04_Y00",
                "reset_port_name": "",
                "en_port_name": ["glb2io_1_X02_Y00"],
                "delay": 0,
                "total_cycle": 42,
            })
            place = (Path(args.app).parent / "design.place").read_text(encoding="utf-8")
            self.assertEqual(place, "".join((
                "io16in_input_clkwrk 1 0\t#I\n",
                "io1_in_en_clkwrk 2 0\t#i\n",
                "io16_output_clkwrk 3 0\t#I\n",
                "io1_output_write_valid_clkwrk 4 0\t#i\n",
            )))


if __name__ == "__main__":
    unittest.main()
