"""``python -m slm_kube``, run from ``deploy/`` by the recipes of the
``justfile``."""

import argparse
import sys

from slm_kube import cluster, dashboards, kind_secrets, measure


def _secrets(_: argparse.Namespace) -> int:
    kind_secrets.write()
    print(f"the Secrets are in {kind_secrets.DIRECTORY}")
    return 0


def _up(_: argparse.Namespace) -> int:
    cluster.up()
    return 0


def _deploy(_: argparse.Namespace) -> int:
    # Checked before anything else: kubectl's own error would not name the
    # recipe that writes the files (C91).
    if problem := kind_secrets.problem():
        print(f"{problem}; write them with `just kind-secrets`", file=sys.stderr)
        return 1
    cluster.deploy()
    return 0


def _measure(_: argparse.Namespace) -> int:
    measure.measure()
    return 0


def _dashboards(_: argparse.Namespace) -> int:
    dashboards.write()
    return 0


def _down(args: argparse.Namespace) -> int:
    cluster.down(everything=args.all)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m slm_kube", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("up", help="create the kind cluster and its platform")
    commands.add_parser("secrets", help="write the ignored Secret files of kind")
    commands.add_parser("deploy", help="apply the kind overlay to the kind cluster")
    commands.add_parser("measure", help="measure the job store on the cluster")
    commands.add_parser("dashboards", help="write deploy/dashboards/ from its source")
    down = commands.add_parser("down", help="delete the kind cluster")
    down.add_argument(
        "--all", action="store_true", help="and the local registries and network"
    )
    args = parser.parse_args(argv)
    handlers = {
        "up": _up,
        "secrets": _secrets,
        "deploy": _deploy,
        "measure": _measure,
        "dashboards": _dashboards,
        "down": _down,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
