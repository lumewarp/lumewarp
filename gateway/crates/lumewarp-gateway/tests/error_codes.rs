mod common;

use std::process::Command;

use common::{bytes, Behavior, Gateway, Mock};
use serde_json::Value;

#[tokio::test]
async fn transform_rejections_return_400_with_documented_codes() {
    // check_code's debug_assert! panics in debug builds for any code missing from error::CODES.
    const {
        assert!(
            cfg!(debug_assertions),
            "run this test in a debug build so check_code's debug_assert! is active"
        );
    }

    let mut mock = Mock::start(Behavior::Json).await;
    let gateway = Gateway::start_from_yaml(
        format!(
            concat!(
                "upstreams:\n",
                "  - {{name: u, kind: openai_compatible, base_url: 'http://{}/prefix/v1'}}\n",
                "models:\n",
                "  - name: bounded\n",
                "    type: llm\n",
                "    upstream: u\n",
                "    upstream_model: actual\n",
                "    max_output_tokens: 64\n",
                "    default_body:\n",
                "      extra:\n",
                "        a: 1\n",
                "    reasoning_effort:\n",
                "      mode: mapped\n",
                "      fragments:\n",
                "        low:\n",
                "          chat_template_kwargs:\n",
                "            enable_thinking: false\n",
                "routers:\n",
                "  - {{name: public, members: [{{model: bounded}}]}}\n",
            ),
            mock.addr
        ),
        &[],
    )
    .await;

    let cases: &[(&[u8], &str)] = &[
        (
            br#"{"model":"public","max_tokens":100}"#,
            "max_output_tokens",
        ),
        (
            br#"{"model":"public","reasoning_effort":"huge"}"#,
            "reasoning_effort",
        ),
        // RequestFields::parse skips unknown nested fields with IgnoredAny (which does not
        // reject lone UTF-16 surrogates), while transform's merge_defaults parses the nested
        // object keys as String and rejects with invalid_body.
        (
            br#"{"model":"public","extra":{"\uD800":1}}"#,
            "invalid_body",
        ),
    ];

    for &(payload, expected_code) in cases {
        let response = gateway
            .request(
                "POST",
                "/v1/chat/completions",
                payload,
                &[("content-type", "application/json")],
            )
            .await;
        assert_eq!(response.status(), 400, "code {expected_code}");
        let body: Value = serde_json::from_slice(&bytes(response).await).unwrap();
        assert_eq!(
            body["error"]["code"], expected_code,
            "unexpected error body: {body}"
        );
        assert_eq!(body["error"]["type"], "invalid_request_error");
    }

    assert!(
        mock.records.try_recv().is_err(),
        "rejected requests must not reach upstream"
    );
}

#[test]
fn openapi_document_lists_transform_error_codes() {
    let output = Command::new(env!("CARGO_BIN_EXE_lumewarp"))
        .arg("openapi")
        .output()
        .expect("run `lumewarp openapi`");
    assert!(
        output.status.success(),
        "`lumewarp openapi` failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let doc: Value = serde_json::from_slice(&output.stdout).expect("valid OpenAPI JSON");
    let codes = doc["components"]["schemas"]["Error"]["properties"]["error"]["properties"]["code"]
        ["enum"]
        .as_array()
        .expect("error.code enum array");
    let chat_400 = doc["paths"]["/v1/chat/completions"]["post"]["responses"]["400"]["description"]
        .as_str()
        .expect("/v1/chat/completions 400 description");

    for code in ["max_output_tokens", "reasoning_effort", "invalid_body"] {
        assert!(
            codes.iter().any(|entry| entry == code),
            "OpenAPI Error.code enum is missing {code}"
        );
        assert!(
            chat_400.contains(&format!("`{code}`: ")),
            "OpenAPI /v1/chat/completions 400 description is missing {code}"
        );
    }
}
