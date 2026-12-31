"""Saved Test now and the upstream model list run on a gateway of the zone, and always
against the configuration that was just saved. Runs under e2e-core.sh.
"""

from stack import wait_for


def test_saved_test_and_model_list_use_the_configuration_just_saved(stack):
    port = stack.start_mock("mock-probe")
    good = f"http://127.0.0.1:{port}/v1"
    # Nothing listens on the discard port.
    bad = "http://127.0.0.1:9/v1"
    # No API key: the gateway must reach it without a credential.
    upstream = stack.ok(
        "POST", "/upstreams", json={"name": "probed", "kind": "vllm", "base_url": good}
    )
    path = f"/upstreams/{upstream['id']}"

    refused = stack.api("POST", f"{path}/test")
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "no_gateway_for_probe"

    gateway = stack.start_gateway()
    wait_for(lambda: gateway.status() is not None, 20, "the gateway is connected")

    # Each probe directly follows a save, with no wait: one answered from the previous
    # snapshot would report the other URL's outcome.
    for _ in range(3):
        for url, reachable in ((bad, False), (good, True)):
            stack.ok("PATCH", path, json={"base_url": url})
            tested = stack.ok("POST", f"{path}/test")
            assert tested["probe"]["ok"] is reachable, tested
            assert tested["probe"]["gateway_id"], tested
            assert tested["credential"] == "none"
            assert stack.ok("GET", path)["probe"]["ok"] is reachable

    listed = stack.api("GET", f"{path}/models")
    assert listed.status_code == 200, listed.text
    assert listed.json()["models"], listed.text
