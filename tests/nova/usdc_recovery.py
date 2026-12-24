"""Pause only the test manager while the guide polls each pending request."""


def recover_usdc(compose, payload, processor, authenticator):
    def node(*args, **kwargs):
        return compose("exec", "-T", "node-test", *args, **kwargs)

    def wait_for(marker, limit):
        # A failed Node process releases the wait even if it missed a checkpoint.
        node(
            "timeout", str(limit), "sh", "-ec",
            'until test -f "$1" || test -f finished; do sleep 0.25; done; test -f "$1"',
            "wait", marker, stage=(f"USDC {marker}", limit),
        )

    node("sh", "-ec", "umask 077; tar -xf -", payload=payload)
    # Keep one process alive so both resume calls use the actual in-memory continuation.
    compose(
        "exec", "-T", "--detach", "node-test", "sh", "-c",
        'umask 077; timeout 650 node --experimental-global-webcrypto usdc_recovery.mjs "$@" '
        '> recovery.log 2>&1; echo "$?" > exit-code; touch finished',
        "recover", processor, authenticator,
    )
    try:
        for phase in ("deposit", "transfer"):
            wait_for(phase + ".ready", 180)
            print(f"Pausing manager for the {phase} timeout", flush=True)
            try:
                compose("pause", "manager")
                node("touch", phase + ".submit")
                wait_for(phase + ".timeout", 210)
            finally:
                compose("unpause", "manager")
            print(f"Resuming the original {phase} by request ID", flush=True)
            node("touch", phase + ".resume")
        wait_for("finished", 180)
        if node("cat", "exit-code") != "0":
            raise RuntimeError("USDC recovery failed in the Node test")
    finally:
        node("cat", "recovery.log", payload=b"")
