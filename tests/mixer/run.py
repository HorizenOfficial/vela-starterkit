"""Deploy the guide's Mixer with Nova and test its callbacks on Vela's simulated chain."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
GUIDE = HERE.parents[1] / "docs" / "4_trigger-contract-app.md"
VELA = "https://github.com/HorizenOfficial/vela.git"
VELA_REVISION = "8df687892b1e4a4f80f55ed95b8ddf793858f6f3"  # v0.4.0
NOVA = "https://github.com/HorizenOfficial/vela-nova.git"
NOVA_REVISION = "b4aefc99bddffd46168ac8410f48d0ab6f1ac84a"  # deployapp --trigger
TEST = "TestStarterKitMixerCallback"


def extract_examples(work):
    # Group snippets by the guide's numbered steps, ignoring unrelated fences.
    guide = GUIDE.read_text(encoding="utf-8")
    sections = re.split(r"^## Step (\d+):.*$", guide, flags=re.M)
    steps = dict(zip(sections[1::2], sections[2::2]))
    sources = {
        "1": ("guest/go.mod", "", 1),
        "2": ("guest/app/types.go", "go", 1),
        "3": ("guest/main.go", "go", 1),
        "4": ("guest/app/app.go", "go", 5),
        "5": ("guest/app/abi.go", "go", 1),
        "6": ("MixerTrigger.sol", "solidity", 1),
        "7": ("guest/app/testdata/execute.json", "json", 1),
    }
    for step, (filename, lang, count) in sources.items():
        blocks = re.findall(r"^```" + lang + r"\n(.*?)^```$", steps.get(step, ""), re.M | re.S)
        if len(blocks) != count:
            raise SystemExit(f"{GUIDE.name} step {step}: expected {count} blocks for {filename}, got {len(blocks)}")
        dest = work / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(blocks), encoding="utf-8")


def check_callbacks(chain, env):
    # go test exits successfully even when its filter matches no tests.
    scenarios = ("payment", "partial_refund", "target_revert", "recovery")
    expected = {f"{TEST}/{name}" for name in scenarios}
    result = subprocess.run(
        ["go", "test", "-json", "-mod=readonly", "-count=1", "-timeout=8m",
         "-run", f"^{TEST}$", "./tests/system"],
        cwd=chain, env=env, stdout=subprocess.PIPE, text=True,
    )
    for line in result.stdout.splitlines():
        event = json.loads(line)
        name = event.get("Test")
        output = event.get("Output", "")
        if event["Action"] == "pass":
            expected.discard(name)
        if result.returncode:
            print(output, end="")
        elif name and "Mixer: " in output:
            print(name.split("/")[-1], output.split("Mixer: ")[-1].strip())
    if result.returncode:
        raise SystemExit(result.returncode)
    if expected:
        raise SystemExit(f"Missing passing subtests: {sorted(expected)}")


def run(work, vela_source, nova_source):
    env = dict(os.environ, GOWORK="off", CGO_ENABLED="1")

    def command(*args, cwd=work):
        subprocess.run(args, cwd=cwd, env=env, check=True)

    def checkout(dest, source, revision):
        command("git", "init", "-q", str(dest))
        command("git", "fetch", "-q", "--depth=1", "--no-tags", source, revision, cwd=dest)
        command("git", "checkout", "-q", "--detach", revision, cwd=dest)

    extract_examples(work)
    chain = work / "chain"
    checkout(chain, vela_source, VELA_REVISION)
    checkout(work / "nova", nova_source, NOVA_REVISION)

    guest = work / "guest"
    shutil.copyfile(HERE / "app" / "deploy_test.go", guest / "app" / "deploy_test.go")
    command("go", "mod", "tidy", cwd=guest)
    command("go", "test", "-count=1", "./app", cwd=guest)
    command("tinygo", "build", "-target=wasip1", "-o", "mixer.wasm", ".", cwd=guest)
    for name in ("package.json", "package-lock.json", "Receiver.sol"):
        shutil.copyfile(HERE / name, work / name)
    # Resolve the guide's vela/contracts/... imports against the pinned checkout.
    (work / "vela").symlink_to(chain / "contracts", target_is_directory=True)
    command("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
    command("node", "node_modules/solc/solc.js", "--bin", "--optimize",
            "--base-path", ".", "--include-path", "node_modules", "-o", "bin",
            "MixerTrigger.sol", "Receiver.sol")

    # The wallet imports Nova's payment module. Keep both checkouts' go.mod
    # files intact and build the guide above outside this test workspace.
    command("go", "work", "init", "./chain", "./nova/wallet", "./nova/runtime/wasm-go")
    env["GOWORK"] = str(work / "go.work")
    test = "mixer_callback_test.go"
    shutil.copyfile(HERE / test, chain / "tests" / "system" / test)
    env["MIXER_FIXTURES"] = str(work)
    check_callbacks(chain, env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vela", type=Path, help="Local Vela Git clone containing the pinned revision")
    parser.add_argument("--nova", type=Path, help="Local Nova Git clone containing the pinned revision")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="starterkit-mixer-") as tmp:
        run(Path(tmp).resolve(), args.vela.resolve(strict=True) if args.vela else VELA,
            args.nova.resolve(strict=True) if args.nova else NOVA)
    print("PASS: Nova deployment, Mixer payment, partial refund, revert and recovery")
