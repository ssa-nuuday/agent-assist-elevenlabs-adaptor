#!/usr/bin/env python3
"""Tear down the Azure resources created by build_adaptr.py / `make deploy`.

Deletes the **resource group**, which removes every service inside it (the App
Service plan + Web Apps, ACR, Log Analytics — and any legacy ACI group). It's the
mirror of build_adaptr.py and reads the same `.env` for the target resource group
and subscription.

Note: `make destroy` (Terraform) only removes the App Service resources it created;
this script deletes the WHOLE resource group, so use it for a full teardown.

Safety
------
Deletion is irreversible. By default this script:
  1. shows the subscription and lists what's in the group, then
  2. asks you to type the resource group name to confirm.
Pass --yes to skip the prompt (for automation), or --dry-run to only list.

Usage
-----
    python cleanup_adaptr.py                      # confirm, then delete rg-<prefix>
    python cleanup_adaptr.py --resource-group rg  # a specific group
    python cleanup_adaptr.py --dry-run            # list what would be deleted
    python cleanup_adaptr.py --yes --no-wait      # delete async, no prompt
"""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys

# Load .env so the target RG/subscription match what build_adaptr.py used.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:  # noqa: BLE001
    pass

HERE = os.path.dirname(os.path.abspath(__file__))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Console helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"\033[36m>\033[0m {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"\033[32m[OK]\033[0m {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"\033[33m[!]\033[0m {msg}", flush=True)


def fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"\033[31m[x] {msg}\033[0m", file=sys.stderr, flush=True)
    sys.exit(1)


# ---------------------------------------------------------------------------
# az CLI wrapper (same discovery as build_adaptr.py)
# ---------------------------------------------------------------------------

def _find_az() -> "str | None":
    override = os.environ.get("AZ_CLI") or os.environ.get("AZ_PATH")
    if override and os.path.exists(override):
        return override
    for sub in ("bin/az.cmd", "wbin/az.cmd", "Scripts/az.bat", "bin/az"):
        matches = sorted(glob.glob(os.path.join(HERE, "azure-cli-*", sub)))
        if matches:
            return matches[-1]
    return shutil.which("az") or shutil.which("az.cmd")


_AZ = _find_az()


def az(*args: str, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess:
    if not _AZ:
        fail("Azure CLI not found. Install it, set $AZ_CLI, or drop an azure-cli-* "
             "folder next to this script.")
    cmd = [_AZ, *args]
    if capture:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    return subprocess.run(cmd, check=check)


def az_query(*args: str) -> str:
    return az(*args, "--output", "tsv", capture=True, check=True).stdout.strip()


def az_show_ok(*args: str) -> bool:
    return az(*args, "--output", "none", capture=True, check=False).returncode == 0


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

def preflight(subscription: str) -> None:
    if not _AZ:
        fail("Azure CLI not found.")
    log(f"Using az CLI: {_AZ}")
    acct = az("account", "show", capture=True, check=False)
    if acct.returncode != 0:
        log("No active Azure session — launching `az login` (a browser window will open)...")
        if az("login", capture=False, check=False).returncode != 0:
            fail("`az login` failed or was cancelled.")
        if az("account", "show", capture=True, check=False).returncode != 0:
            fail("Still not signed in to Azure after `az login`.")
    if subscription:
        log(f"Setting subscription {subscription}")
        az("account", "set", "--subscription", subscription)
    name = az_query("account", "show", "--query", "name")
    sub_id = az_query("account", "show", "--query", "id")
    ok(f"Using Azure subscription: {name} ({sub_id})")


def list_resources(rg: str) -> int:
    """Print resources in the group; return the count."""
    proc = az("resource", "list", "--resource-group", rg,
              "--query", "[].{name:name, type:type}", "--output", "table",
              capture=True, check=False)
    out = (proc.stdout or "").strip()
    if out:
        print(out)
        # header + separator lines aren't resources
        return max(0, len(out.splitlines()) - 2)
    print("  (group is empty)")
    return 0


def confirm(rg: str) -> None:
    warn(f"This will permanently DELETE resource group '{rg}' and everything in it.")
    try:
        typed = input(f"  Type the resource group name to confirm: ").strip()
    except EOFError:
        fail("No input available; re-run with --yes to confirm non-interactively.")
    if typed != rg:
        fail("Name did not match — aborted. Nothing was deleted.")


def remove_deploy_state() -> None:
    path = os.path.join(HERE, ".deploy.env")
    if os.path.exists(path):
        try:
            os.unlink(path)
            ok("Removed local .deploy.env (referenced the deleted resources).")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(
        description="Delete the Azure resource group (and all services inside it).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--subscription", default=os.environ.get("AZURE_SUBSCRIPTION_ID", ""),
                   help="Azure subscription ID (defaults to current az context).")
    p.add_argument("--prefix", default=os.environ.get("AZURE_PREFIX", "audiohook-poc"),
                   help="Naming prefix (used for the default resource group name).")
    p.add_argument("--resource-group",
                   default=os.environ.get("AZURE_RESOURCE_GROUP")
                   or os.environ.get("RESOURCE_GROUP", ""),
                   help="Resource group to delete (default: rg-<prefix>).")
    p.add_argument("--yes", action="store_true",
                   help="Skip the confirmation prompt (dangerous).")
    p.add_argument("--no-wait", action="store_true",
                   help="Start the delete and return immediately (don't wait for completion).")
    p.add_argument("--dry-run", action="store_true",
                   help="Only show what would be deleted; delete nothing.")
    args = p.parse_args()

    rg = args.resource_group or f"rg-{args.prefix}"

    preflight(args.subscription)

    if not az_show_ok("group", "show", "--name", rg):
        ok(f"Resource group '{rg}' does not exist — nothing to clean up.")
        remove_deploy_state()
        return

    log(f"Resources in '{rg}':")
    count = list_resources(rg)

    if args.dry_run:
        warn(f"--dry-run: would delete resource group '{rg}' and the {count} resource(s) above.")
        return

    if not args.yes:
        confirm(rg)

    log(f"Deleting resource group '{rg}'{' (async)' if args.no_wait else ''}...")
    delete_args = ["group", "delete", "--name", rg, "--yes"]
    if args.no_wait:
        delete_args.append("--no-wait")
    az(*delete_args, capture=False, check=True)

    if args.no_wait:
        ok(f"Delete started for '{rg}'. It will finish in the background "
           f"(check with: az group show -n {rg}).")
    else:
        ok(f"Deleted resource group '{rg}' and all resources inside it.")
    remove_deploy_state()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() if hasattr(exc, "stderr") else ""
        fail(f"Azure CLI command failed (exit {exc.returncode}).\n{detail}")
    except KeyboardInterrupt:
        fail("Interrupted.")
