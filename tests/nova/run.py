"""Test a Nova payment from deposit to claim on a fresh local Starter Kit."""

import argparse
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tarfile
from threading import Timer

HERE = Path(__file__).resolve().parent
KIT = HERE.parents[1] / "dockerfiles"
MOCK_SHA256 = "ae98759113e7e4bdbfe664ff59bedca1c3827b350f589d9b72822a1440de7b09"
SHA256 = {
    "novaw-linux": "41561bcc0164950aa7eee0e8a7e7dfbfe14cd2af519b58a17ec7ab1d063771b9",
    "payment_app.wasm": "a29ce8d49ddc25f002f11690033da389e09df6136a399f69d02ca0aa88ad6769",
    "wallet.conf.template": "13ce773a20f4099e6409f11d54c92495d8e328c8240ea2d8586db1e14e225ed8",
}
# Shell variables otherwise override the dev account and Compose settings.
ENV = {
    key: os.environ[key]
    for key in (
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "XDG_RUNTIME_DIR",
        "ProgramFiles",
        "ProgramData",
        "LOCALAPPDATA",
        "APPDATA",
        "COMSPEC",
        "PATHEXT",
        "DOCKER_CONFIG",
        "DOCKER_CONTEXT",
        "DOCKER_HOST",
    )
    if key in os.environ
}


def stop_command(proc):
    # Terminate only this command and its Compose plugin, before running down.
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        finally:
            proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def docker(*args, timeout=20, payload=None, step=None, stage=None):
    # Keep config (including the dev keys) and service logs out of the test output.
    step = step or " ".join(args[:2])
    if stage is not None:
        # Docker also needs time to unpack the payload and return the result.
        label, limit = stage
        step = f"{step} ({label})"
        timeout = limit + 30
    with subprocess.Popen(
        ["docker", *args],
        env=ENV,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
    ) as proc:
        # Windows can block writing the tar stream before communicate starts waiting.
        expired = False

        def on_timeout():
            nonlocal expired
            expired = True
            stop_command(proc)

        timer = Timer(timeout, on_timeout)
        timer.start()
        try:
            stdout, _ = proc.communicate(payload, timeout=timeout + 12)
        except KeyboardInterrupt:
            stop_command(proc)
            raise
        except subprocess.TimeoutExpired:
            stop_command(proc)
            raise RuntimeError(f"Docker {step} timed out after {timeout}s") from None
        finally:
            timer.cancel()
            timer.join()
    if expired:
        raise RuntimeError(f"Docker {step} timed out after {timeout}s")
    if payload is not None:
        # Only the test helper writes here. It never echoes raw wallet output.
        print(stdout.decode().strip(), flush=True)
        if proc.returncode == 124 and stage is not None:
            raise RuntimeError(f"{label} timed out after {limit}s")
    if proc.returncode:
        raise RuntimeError(f"Docker {step} failed (exit {proc.returncode})")
    return stdout.decode().strip()


def preflight(config, project):
    for kind in ("networks", "volumes"):
        for key, resource in config[kind].items():
            if resource.get("external") or resource["name"] != f"{project}_{key}":
                raise RuntimeError(f"Expected project-scoped {kind}")
    if not all(network.get("internal") for network in config["networks"].values()):
        raise RuntimeError("Both test networks must be internal")
    services = config["services"]
    for name, service in services.items():
        if (
            any(service.get(k) for k in ("privileged", "devices", "ports", "container_name", "network_mode"))
            or any(v["type"] != "volume" for v in service.get("volumes", []))
            or service.get("restart") != "no"
        ):
            raise RuntimeError(f"Unexpected isolation settings for {name}")
    if (
        services["deployer"]["environment"]["NETWORK"] != "local"
        or services["manager"]["environment"]["CHANNEL_TYPE"] != "tcp"
        or services["authorityservice"]["environment"]["CHAIN_ID"] != "31337"
    ):
        raise RuntimeError("Expected the local TCP configuration for Anvil 31337")

    subnet = ipaddress.ip_network(config["networks"]["pes_network"]["ipam"]["config"][0]["subnet"])
    networks = docker("network", "ls", "-q").split()
    if networks:
        for network in json.loads(docker("network", "inspect", *networks)):
            for item in network["IPAM"].get("Config") or []:
                if item.get("Subnet") and subnet.overlaps(ipaddress.ip_network(item["Subnet"])):
                    raise RuntimeError(f"Subnet {subnet} is already in use. No services started.")
    docker(
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        *{s["image"] for s in services.values()},
        step="image check (preload the test images)",
    )


def release_files(directory):
    files = {}
    for name, expected in SHA256.items():
        data = (directory / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise RuntimeError(f"SHA-256 mismatch for {name}. Use the Nova v0.3.0 release.")
        files[name] = data
    return files


def mock_bytecode(directory):
    # Use the generated Vela binding as data only. Do not execute Go code.
    binding = (directory / "MockERC20.go").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(binding).hexdigest() != MOCK_SHA256:
        raise RuntimeError("SHA-256 mismatch for MockERC20.go. Use Vela v0.3.0.")
    return re.search(rb'Bin: "(0x[0-9a-fA-F]+)"', binding)[1]


def wallet_payload(directory, account, erc20=False, reports=False, recovery=None):
    files = release_files(directory)
    files["test-account"] = account.removeprefix("0x").encode()
    files["wallet.py"] = (HERE / "wallet.py").read_bytes()
    if reports:
        files["reports.py"] = (HERE / "reports.py").read_bytes()
    if recovery:
        path, digest = recovery
        wallet = Path(path).read_bytes()
        if hashlib.sha256(wallet).hexdigest() != digest.lower():
            raise RuntimeError("SHA-256 mismatch for the local recovery wallet")
        files["novaw-linux"] = wallet
        files["deposit_recovery.py"] = (HERE / "deposit_recovery.py").read_bytes()
    if erc20 or reports or recovery:
        files["erc20.py"] = (HERE / "erc20.py").read_bytes()
    if erc20:
        files["mock.hex"] = mock_bytecode(directory)
        files["multi_app.py"] = (HERE / "multi_app.py").read_bytes()
    return archive_files(files)


def archive_files(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.mode = 0o700 if name == "novaw-linux" else 0o600
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def has_resources(project):
    label = f"label=com.docker.compose.project={project}"
    return any(
        docker(*args, "--filter", label)
        for args in (
            ("ps", "-aq"),
            ("network", "ls", "-q"),
            ("volume", "ls", "-q"),
        )
    )


def recover_deposit(compose):
    def run_stage(name, limit):
        compose(
            "exec", "-T", "nova-test", "sh", "-ec",
            'umask 077; exec timeout "$1" python -uB deposit_recovery.py "$2" 2>&1', "test", str(limit), name,
            stage=(f"Deposit {name}", limit), payload=b"",
        )

    # Keep Anvil and the subgraph live. Only our own manager stops processing requests.
    try:
        compose("pause", "manager")
        run_stage("submit", 60)
    except (Exception, KeyboardInterrupt):
        # The pause may have succeeded even if the Docker client was interrupted.
        try:
            compose("unpause", "manager")
        except (RuntimeError, OSError) as error:
            print(f"Could not resume manager: {error}", file=sys.stderr, flush=True)
        raise
    compose("unpause", "manager")
    run_stage("recover", 180)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path, help="directory with the three Nova v0.3.0 release files")
    parser.add_argument("--stop-authority", action="store_true", help="simulate an outage (expect exit 1)")
    parser.add_argument(
        "--vela-version", choices=("v0.3.0", "v0.4.0"),
        help="Select the Vela Docker images. The default comes from the Starter Kit.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reports", action="store_true", help="verify ETH balance and transaction history reports")
    mode.add_argument("--erc20", action="store_true", help="run the six-decimal mock USDC scenario")
    mode.add_argument("--mixed", action="store_true", help="test ETH and mock USDC claims in both orders")
    mode.add_argument("--multi-app", action="store_true", help="test ETH and mock USDC across two Nova apps")
    mode.add_argument("--allowlists", action="store_true", help="compare ETH-only and ETH + USDC apps")
    mode.add_argument(
        "--confirmations", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="exercise delayed and failed requests with the guide and a local TypeScript package",
    )
    mode.add_argument(
        "--usdc-recovery", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="resume a mock USDC payment after deposit and transfer timeouts with the TypeScript guide",
    )
    mode.add_argument(
        "--usdc-rpc-recovery", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="resume a mock USDC payment after RPC disconnects during deposit and transfer confirmation",
    )
    mode.add_argument(
        "--usdc-hash-recovery", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="resume a mock USDC payment by transaction hash after losing approval, deposit and transfer receipts",
    )
    mode.add_argument(
        "--usdc-preparation-recovery", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="resume a confirmed mock USDC deposit after losing the TEE key response before transfer",
    )
    mode.add_argument(
        "--usdc-restart-recovery", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="resume a mock USDC payment from transaction hashes after restarting the client",
    )
    mode.add_argument(
        "--usdc-broadcast-recovery", type=Path, nargs=2, metavar=("GUIDE", "TYPESCRIPT"),
        help="recover a mock USDC payment after losing the RPC replies before receiving any hashes",
    )
    mode.add_argument(
        "--deposit-recovery", nargs=2, metavar=("WALLET", "SHA256"),
        help="test a submitted deposit timeout with a local Nova wallet and its expected SHA-256",
    )
    args = parser.parse_args()
    if args.deposit_recovery and args.stop_authority:
        parser.error("--deposit-recovery needs a running authority service")
    if args.confirmations and args.stop_authority:
        parser.error("--confirmations needs a running authority service")
    if args.usdc_recovery and args.stop_authority:
        parser.error("--usdc-recovery needs a running authority service")
    disconnect = None
    if args.usdc_rpc_recovery:
        disconnect = "rpc"
    elif args.usdc_hash_recovery:
        disconnect = "hash"
    elif args.usdc_preparation_recovery:
        disconnect = "preparation"
    elif args.usdc_restart_recovery:
        disconnect = "restart"
    elif args.usdc_broadcast_recovery:
        disconnect = "broadcast"
    if disconnect and args.stop_authority:
        parser.error(f"--usdc-{disconnect}-recovery needs a running authority service")
    guide_args = (
        args.confirmations or args.usdc_recovery or args.usdc_rpc_recovery
        or args.usdc_hash_recovery or args.usdc_preparation_recovery or args.usdc_restart_recovery
        or args.usdc_broadcast_recovery
    )
    two_apps = args.multi_app or args.allowlists
    use_token = args.erc20 or args.mixed or two_apps
    wallet_timeout = 600 if args.mixed else 300
    script = "erc20.py" if use_token else "wallet.py"
    if two_apps:
        wallet_timeout = 900
        script = "multi_app.py"
    if args.reports:
        wallet_timeout = 900
        script = "reports.py"
    project = "nova-smoke-" + secrets.token_hex(6)

    def compose(*command, **kwargs):
        return docker(
            "compose",
            "-p",
            project,
            "--env-file",
            KIT / ".env.dev",
            "-f",
            KIT / "docker-compose.yml",
            "-f",
            HERE / "compose.yaml",
            *(["--profile", "confirmations"] if guide_args else []),
            *command,
            step=f"compose {command[0]}",
            **kwargs,
        )

    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith(("unix://", "npipe://")):
        raise RuntimeError("Use a local Docker Engine")
    # Keep cleanup on this engine even if another shell switches contexts.
    ENV.pop("DOCKER_CONTEXT", None)
    ENV["DOCKER_HOST"] = endpoint
    if args.vela_version:
        ENV["VELA_IMAGE_TAG"] = args.vela_version
    config = json.loads(compose("config", "--format", "json"))
    if guide_args:
        from confirmations import confirmation_files

        wasm = release_files(args.artifacts)["payment_app.wasm"]
        mock = mock_bytecode(args.artifacts) if args.usdc_recovery or disconnect else None
        node_payload = archive_files(confirmation_files(*guide_args, wasm, mock=mock, disconnect=disconnect))
        payload = archive_files({"wallet.py": (HERE / "wallet.py").read_bytes()})
        wallet_timeout = 45
        entry = ["-c", "import sys, wallet; wallet.check_chain(*sys.argv[1:])"]
    else:
        account = config["services"]["deployer"]["environment"]["PRIVATE_KEY"]
        payload = wallet_payload(
            args.artifacts, account, erc20=use_token, reports=args.reports, recovery=args.deposit_recovery,
        )
        entry = ["deposit_recovery.py", "setup"] if args.deposit_recovery else [script]
    preflight(config, project)
    if has_resources(project):
        raise RuntimeError(f"Compose project {project} already exists")

    print(f"Starting {project}", flush=True)
    completed = False
    try:
        compose("up", "--pull", "never", "--no-build", "-d", timeout=180)
        if args.stop_authority:
            print("Stopping authorityservice for the negative test", flush=True)
            compose("stop", "--timeout", "8", "authorityservice", timeout=25)
        deployed = compose(
            "exec",
            "-T",
            "manager",
            "grep",
            "-E",
            "^CHAIN_(PROCESSOR|TEEAUTHENTICATOR)_ADDRESS=",
            "/deploy-data/deployed_addresses.env",
        )
        addresses = dict(re.findall(r"""^CHAIN_(\w+)_ADDRESS=['"]?(0x[a-fA-F0-9]{40})""", deployed, re.M))
        print("Checking local Anvil" if guide_args else "Checking the Nova wallet", flush=True)
        compose(
            "exec",
            "-T",
            "nova-test",
            "sh",
            "-ec",
            f'umask 077; tar -xf -; exec timeout {wallet_timeout} python -uB "$@" 2>&1',
            "test",
            *entry,
            addresses["PROCESSOR"],
            addresses["TEEAUTHENTICATOR"],
            *(["--mixed"] if args.mixed else []),
            *(["--allowlists"] if args.allowlists else []),
            stage=("Anvil check" if guide_args else "Nova wallet test", wallet_timeout),
            payload=payload,
        )
        if args.deposit_recovery:
            recover_deposit(compose)
        if args.usdc_recovery:
            from usdc_recovery import recover_usdc

            recover_usdc(compose, node_payload, addresses["PROCESSOR"], addresses["TEEAUTHENTICATOR"])
        if args.confirmations or disconnect:
            if disconnect:
                scenario = "RPC" if disconnect == "rpc" else disconnect
                print(f"Checking USDC {scenario} recovery", flush=True)
                node_script = "usdc_recovery.mjs"
                label = f"Node USDC {scenario} recovery test"
            else:
                print("Checking registration and deployment confirmations", flush=True)
                node_script = "confirmations.mjs"
                label = "Node confirmation test"
            node_timeout = 650
            compose(
                "exec", "-T", "node-test", "sh", "-ec",
                f'umask 077; tar -xf -; exec timeout {node_timeout} '
                f'node --experimental-global-webcrypto {node_script} "$@" 2>&1',
                "test", addresses["PROCESSOR"], addresses["TEEAUTHENTICATOR"],
                *([disconnect] if disconnect else []),
                stage=(label, node_timeout), payload=node_payload,
            )
        if args.stop_authority:
            raise RuntimeError("Wallet unexpectedly succeeded during the outage")
        completed = True
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        print(f"Removing {project}", flush=True)
        try:
            compose("down", "--volumes", "--timeout", "12", timeout=90)
            if has_resources(project):
                raise RuntimeError("Resources remain after compose down")
        except (RuntimeError, OSError) as error:
            message = f"Cleanup failed for {project}: {error}"
            if completed:
                raise RuntimeError(message) from error
            # Keep the original test failure or interrupt as the exit reason.
            print(message, file=sys.stderr, flush=True)
        else:
            print(f"Removed {project}", flush=True)
    if args.deposit_recovery:
        print("PASS: recovered one timed-out ETH deposit by request ID and reconciled fees")
        return
    if args.usdc_recovery:
        print("PASS: resumed one mock USDC payment after deposit and transfer timeouts")
        return
    if args.usdc_preparation_recovery:
        print("PASS: resumed transfer preparation after one confirmed USDC deposit and a lost TEE key response")
        return
    if args.usdc_restart_recovery:
        print("PASS: recovered one mock USDC payment from transaction hashes across client restarts")
        return
    if args.usdc_broadcast_recovery:
        print("PASS: recovered one mock USDC payment after losing three broadcast replies")
        return
    if args.usdc_hash_recovery:
        print("PASS: resumed one mock USDC payment by approval, deposit and transfer transaction hashes")
        return
    if args.usdc_rpc_recovery:
        print("PASS: resumed one mock USDC payment after deposit and transfer RPC disconnects")
        return
    if args.confirmations:
        print("PASS: delayed confirmation, rejected registration and failed deployment")
        return
    if args.reports:
        print("PASS: Nova deposit -> private transfer -> withdrawal -> request and download reports")
        return
    if args.allowlists:
        print("PASS: Nova ETH-only app refunded mock USDC and the second app accepted it")
        return
    if args.multi_app:
        print("PASS: Nova ETH + mock USDC across two apps, isolated balances and combined claims")
        return
    if args.mixed:
        print("PASS: Nova ETH + mock USDC in one app, both claim orders")
        return
    asset = " mock USDC" if args.erc20 else ""
    print(f"PASS: Nova{asset} deposit -> private transfer -> withdrawal -> claim")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Interrupted")
    except (RuntimeError, OSError, KeyError, ValueError) as error:
        sys.exit(f"FAIL: {error}")
