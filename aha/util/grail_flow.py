import json
import os
import re
import subprocess
from pathlib import Path


_MISSING = object()
_START_FIELDS = {
    "write_data_starting_addr": "write_start",
    "read_data_starting_addr": "read_start",
    "mux_write_data_starting_addr": "mux_write_start",
}


def _typed_value(values, key):
    if not isinstance(values, dict) or key not in values:
        return _MISSING
    value = values[key]
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
    ):
        return value[1]
    return value


def _controller_deployment(config, *, pond, node):
    if config is _MISSING:
        return {}
    if not isinstance(config, dict):
        raise ValueError(f"CoreIR controller {node!r} config must be an object")
    deployment = {}
    for controller, values in config.items():
        if not isinstance(controller, str):
            raise ValueError(f"CoreIR controller {node!r} has a non-string config key")
        if controller == "init":
            deployment["init"] = values
            continue
        if not isinstance(values, dict):
            continue
        if not any(source_name in values for source_name in _START_FIELDS):
            continue
        normalized = controller
        if (
            pond or controller in ("agg2sram", "sram2tb")
        ) and re.search(r"_\d+$", normalized) is None:
            normalized += "_0"
        for source_name, deployment_name in _START_FIELDS.items():
            if source_name not in values:
                continue
            source = values[source_name]
            if (
                not isinstance(source, list)
                or len(source) != 1
                or isinstance(source[0], bool)
                or not isinstance(source[0], int)
            ):
                raise ValueError(
                    f"CoreIR controller {node!r}.{controller}.{source_name} "
                    "must contain exactly one integer"
                )
            key = f"{normalized}_{deployment_name}"
            if key in deployment:
                raise ValueError(f"CoreIR controller {node!r} duplicates deployment field {key}")
            deployment[key] = source[0]
    return deployment


def _controller_source(instance, *, pond, node):
    metadata = instance.get("metadata")
    modargs = instance.get("modargs")
    metadata_config = _typed_value(metadata, "config")
    modargs_config = _typed_value(modargs, "config")
    candidates = []
    config_init_candidates = []
    for config in (metadata_config, modargs_config):
        if config is _MISSING:
            continue
        candidate = _controller_deployment(config, pond=pond, node=node)
        config_init = candidate.pop("init", _MISSING)
        candidates.append(candidate)
        if config_init is not _MISSING and config_init is not None:
            config_init_candidates.append(config_init)
    if candidates and any(candidate != candidates[0] for candidate in candidates[1:]):
        raise ValueError(
            f"CoreIR controller {node!r} metadata and modargs disagree on deployment starts"
        )
    deployment = dict(candidates[0]) if candidates else {}

    init_candidates = [
        value for value in (
            *config_init_candidates,
            _typed_value(metadata, "init"),
            _typed_value(modargs, "init"),
        )
        if value is not _MISSING and value is not None
    ]
    if init_candidates and any(value != init_candidates[0] for value in init_candidates[1:]):
        raise ValueError(f"CoreIR controller {node!r} metadata and modargs disagree on init")
    if init_candidates:
        init = init_candidates[0]
        dense = isinstance(init, list) and all(
            not isinstance(value, bool) and isinstance(value, int)
            for value in init
        )
        sparse = isinstance(init, list) and all(
            isinstance(entry, list)
            and len(entry) == 2
            and all(
                not isinstance(value, bool) and isinstance(value, int)
                for value in entry
            )
            for entry in init
        )
        if not (dense or sparse):
            raise ValueError(
                f"CoreIR controller {node!r} init must be dense integers "
                "or sparse [address, data] pairs"
            )
        deployment["init"] = [
            list(entry) for entry in init
        ] if sparse and init else list(init)
    return deployment


def capture_source_deployment(path):
    """Capture controller starts and SRAM contents before invoking the mapper."""
    with Path(path).open(encoding="utf-8") as stream:
        document = json.load(stream)
    top = document.get("top")
    if not isinstance(top, str) or top.count(".") != 1:
        raise ValueError("CoreIR design must name its top as namespace.module")
    namespace, module = top.split(".")
    try:
        instances = document["namespaces"][namespace]["modules"][module]["instances"]
    except (KeyError, TypeError) as error:
        raise ValueError(f"CoreIR top {top!r} has no instance table") from error
    if not isinstance(instances, dict):
        raise ValueError(f"CoreIR top {top!r} instances must be an object")

    captured = {}
    for node, instance in instances.items():
        if not isinstance(node, str) or not isinstance(instance, dict):
            raise ValueError(f"CoreIR top {top!r} has a malformed instance")
        reference = instance.get("genref", instance.get("modref"))
        if reference not in ("cgralib.Mem", "cgralib.Pond"):
            continue
        captured[node] = _controller_source(
            instance,
            pond=reference == "cgralib.Pond",
            node=node,
        )
    return captured


def assemble_deployment(mapping, fabric, source, *, ready_valid=False):
    """Associate retained logical facts with mapped fabric ownership."""
    raw_instances = fabric.get("instances")
    if not isinstance(raw_instances, list):
        raise ValueError("Garnet fabric instances must be an array")
    instances = {}
    for item in raw_instances:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("Garnet fabric contains a malformed instance")
        instance_id = item["id"]
        if instance_id in instances:
            raise ValueError(f"Garnet fabric contains duplicate instance {instance_id!r}")
        instances[instance_id] = item

    deployment = {}
    owners = {}
    mapped_nodes = set()
    for decision in mapping.decisions:
        instance = instances.get(decision.instance)
        if instance is None:
            raise ValueError(f"mapping decision names unknown fabric instance {decision.instance!r}")
        attrs = instance.get("attrs")
        if not isinstance(attrs, dict):
            raise ValueError(f"fabric instance {decision.instance!r} has malformed attributes")
        if attrs.get("native_kind") not in ("memory", "pond"):
            continue
        if not isinstance(decision.node, str) or not decision.node:
            raise ValueError("mapping controller decision requires a stable logical node ID")
        if decision.node not in source:
            raise ValueError(
                f"mapped controller node {decision.node!r} has no captured CoreIR deployment metadata"
            )
        previous = owners.get(decision.instance)
        if previous is not None and previous != decision.node:
            raise ValueError(
                f"fabric controller {decision.instance!r} is assigned to both "
                f"{previous!r} and {decision.node!r}"
            )
        owners[decision.instance] = decision.node
        mapped_nodes.add(decision.node)
        deployment[decision.node] = dict(source[decision.node])

    missing = sorted(set(source) - mapped_nodes)
    if missing:
        raise ValueError(f"CoreIR controllers were not mapped to Garnet: {missing}")

    if ready_valid:
        for io in mapping.io:
            instance = instances.get(io.instance)
            if instance is None:
                raise ValueError(f"mapping I/O names unknown fabric instance {io.instance!r}")
            attrs = instance.get("attrs")
            if not isinstance(attrs, dict) or attrs.get("native_kind") != "io":
                raise ValueError(f"mapping I/O instance {io.instance!r} is not a fabric I/O endpoint")
            if not isinstance(io.node, str) or not io.node:
                raise ValueError("mapping I/O requires a stable logical node ID")
            previous = owners.get(io.instance)
            if previous is not None and previous != io.node:
                raise ValueError(
                    f"fabric I/O {io.instance!r} is assigned to both "
                    f"{previous!r} and {io.node!r}"
                )
            if io.node in deployment:
                raise ValueError(
                    f"logical node {io.node!r} is deployed as both controller and I/O"
                )
            owners[io.instance] = io.node
            deployment[io.node] = {"ready_valid_mode": 1}
    return deployment


def _mapping_paths(app):
    app_dir = Path(app).parent
    return app_dir / "design.grail.fabric.json", app_dir / "design.grail.mapping.json"


def _grail_command(julia, project, driver, app, fabric, mapping):
    return [
        str(julia),
        f"--project={Path(project)}",
        str(Path(driver)),
        str(Path(app)),
        str(Path(fabric)),
        str(Path(mapping)),
    ]


def _io_instance(document, instance_id):
    matches = [item for item in document.get("instances", ()) if item.get("id") == instance_id]
    if len(matches) != 1:
        raise ValueError(
            f"mapping I/O instance {instance_id!r} resolves to {len(matches)} fabric instances"
        )
    instance = matches[0]
    attrs = instance.get("attrs")
    if not isinstance(attrs, dict) or attrs.get("native_kind") != "io":
        raise ValueError(f"mapping I/O instance {instance_id!r} is not a Garnet I/O endpoint")
    return attrs


def _physical_io_name(io, attrs):
    if attrs.get("direction") != io.direction:
        raise ValueError(
            f"mapping I/O node {io.node!r} direction {io.direction!r} disagrees with fabric endpoint"
        )
    native_width = attrs.get("native_width")
    x = attrs.get("x")
    y = attrs.get("y")
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (native_width, x, y)):
        raise ValueError(f"mapping I/O instance {io.instance!r} has malformed physical coordinates or width")
    if native_width < 1 or x < 0 or y < 0:
        raise ValueError(f"mapping I/O instance {io.instance!r} has negative coordinates or invalid width")
    prefix = "glb2io" if io.direction == "input" else "io2glb"
    return f"{prefix}_{native_width}_X{x:02X}_Y{y:02X}"


def write_aha_collateral(args, mapping, fabric, interfaces, total_cycle):
    """Write the unchanged AHA bitstream metadata and I/O placement boundary."""
    interfaces = set(interfaces)
    inputs = []
    outputs = []
    enable_ports = []
    reset_port = ""
    valid_port = ""
    placement_lines = []
    mapped_instances = set()

    for io in mapping.io:
        if io.instance in mapped_instances:
            raise ValueError(f"fabric I/O endpoint {io.instance!r} is mapped more than once")
        mapped_instances.add(io.instance)
        attrs = _io_instance(fabric, io.instance)
        physical_name = _physical_io_name(io, attrs)
        if physical_name not in interfaces:
            raise ValueError(
                f"mapped physical I/O {physical_name!r} is absent from the live Garnet interface"
            )
        tag = "i" if attrs["native_width"] == 1 else "I"
        placement_lines.append(f"{io.node} {attrs['x']} {attrs['y']}\t#{tag}\n")

        if io.direction == "input":
            inputs.append(physical_name)
            if "reset" in io.node:
                if reset_port:
                    raise ValueError("mapping contains more than one reset input")
                reset_port = physical_name
            if "in_en" in io.node:
                enable_ports.append(physical_name)
        elif io.direction == "output":
            outputs.append(physical_name)
            if "valid" in io.node:
                if valid_port:
                    raise ValueError("mapping contains more than one valid output")
                valid_port = physical_name
        else:
            raise ValueError(f"unsupported mapping I/O direction {io.direction!r}")

    visible_inputs = list(inputs)
    if len(visible_inputs) > 1:
        if reset_port in visible_inputs:
            visible_inputs.remove(reset_port)
        for enable_port in enable_ports:
            if enable_port in visible_inputs:
                visible_inputs.remove(enable_port)

    visible_outputs = list(outputs)
    if len(visible_outputs) > 1:
        if not valid_port:
            raise ValueError("mapping has multiple outputs but no valid endpoint")
        visible_outputs.remove(valid_port)

    config = {
        "input_filename": args.input,
        "bitstream": args.output,
        "gold_filename": args.gold,
        "output_port_name": visible_outputs,
        "input_port_name": visible_inputs,
        "valid_port_name": valid_port,
        "reset_port_name": reset_port,
        "en_port_name": enable_ports,
        "delay": 0,
        "total_cycle": total_cycle,
    }
    config_path = Path(f"{args.output}.json")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as stream:
        json.dump(config, stream, indent=2)
        stream.write("\n")

    placement_path = Path(args.app).parent / "design.place"
    with placement_path.open("w", encoding="utf-8") as stream:
        stream.writelines(placement_lines)


def run_grail_flow(
    garnet,
    args,
    *,
    julia,
    project,
    driver,
    source_deployment_reader=None,
    bridge_cls=None,
    command_runner=subprocess.check_call,
    mapping_reader=None,
    total_cycle_reader=None,
):
    """Map one app before PNR, then lower through the same live Garnet object."""
    if bridge_cls is None or mapping_reader is None:
        from garnet_grail import GarnetDesign, MappingPackage

        bridge_cls = GarnetDesign if bridge_cls is None else bridge_cls
        mapping_reader = MappingPackage.read if mapping_reader is None else mapping_reader
    if total_cycle_reader is None:
        from mini_mapper import get_total_cycle_from_app

        total_cycle_reader = get_total_cycle_from_app
    if source_deployment_reader is None:
        source_deployment_reader = capture_source_deployment


    source_deployment = source_deployment_reader(args.app)
    design = bridge_cls(garnet)
    fabric_path, mapping_path = _mapping_paths(args.app)
    design.write_fabric(fabric_path)
    fabric = design.fabric_document()
    command_runner(_grail_command(julia, project, driver, args.app, fabric_path, mapping_path))

    mapping = mapping_reader(mapping_path)
    deployment = assemble_deployment(
        mapping,
        fabric,
        source_deployment,
        ready_valid=os.environ.get("DENSE_READY_VALID") == "1",
    )
    native = design.lower_mapping(mapping, deployment=deployment, compress=True)
    design.write_bitstream(args.output, native, args.glb_tile_mem_size)
    write_aha_collateral(
        args,
        mapping,
        fabric,
        garnet.interconnect.interface(),
        total_cycle_reader(args.app),
    )
    return native
