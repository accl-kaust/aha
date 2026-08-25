#!/usr/bin/env python3
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from aha.util.grail_flow import run_grail_flow


def _parse_arguments(argv):
    if "--" not in argv:
        raise ValueError("grail_pnr requires `--` before Garnet arguments")
    boundary = argv.index("--")
    parser = argparse.ArgumentParser(
        description="Map a live Garnet design with Grail before native lowering"
    )
    parser.add_argument("--julia", default="julia")
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--driver", required=True, type=Path)
    options = parser.parse_args(argv[:boundary])
    garnet_argv = argv[boundary + 1:]
    if not garnet_argv:
        raise ValueError("grail_pnr requires Garnet arguments after `--`")
    return options, garnet_argv


def _parse_garnet(garnet_cli, argv):
    original = sys.argv
    try:
        sys.argv = [str(Path.cwd() / "garnet.py"), *argv]
        return garnet_cli.parse_args()
    finally:
        sys.argv = original


def main(argv=None):
    options, garnet_argv = _parse_arguments(list(sys.argv[1:] if argv is None else argv))
    sys.path.insert(0, str(Path.cwd()))
    import garnet as garnet_cli

    args, io_sides = _parse_garnet(garnet_cli, garnet_argv)
    if args.daemon is not None:
        raise ValueError("the Grail mapper is a one-shot pre-PNR flow and does not accept --daemon")
    if args.pipeline_pnr:
        raise ValueError("--pipeline-pnr belongs to Archipelago and is invalid with the Grail mapper")
    if args.end_to_end:
        raise ValueError("--end-to-end is unavailable with the Grail mapper")
    if not all((args.app, args.input, args.output, args.gold)):
        raise ValueError("Grail mapping requires input app, input data, output bitstream, and gold data")

    started = time.time()
    live_garnet = garnet_cli.Garnet(args, io_sides)
    print(f"[INFO] Garnet build: {time.time() - started:.2f}s", flush=True)
    run_grail_flow(
        live_garnet,
        args,
        julia=options.julia,
        project=options.project,
        driver=options.driver,
    )


if __name__ == "__main__":
    main()
