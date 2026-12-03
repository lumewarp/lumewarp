use std::{sync::Arc, time::Duration};

use hyper::{
    header::{HeaderName, HeaderValue},
    HeaderMap,
};

use super::*;
use crate::balance;

fn headers(values: &[(&'static str, &str)]) -> HeaderMap {
    let mut map = HeaderMap::new();
    for (name, value) in values {
        map.append(
            HeaderName::from_static(name),
            HeaderValue::from_str(value).unwrap(),
        );
    }
    map
}

fn hash_of(value: &str) -> Option<u64> {
    Some(balance::sticky_hash(value.as_bytes()))
}

#[test]
fn session_sources_are_checked_in_order() {
    let body = || Some(Cow::Borrowed("body"));
    // `x-lumewarp-session-id` wins wherever it sits in the request, then
    // another session header, then the body.
    let map = headers(&[
        ("x-claude-code-session-id", "generic"),
        (SESSION_HEADER, "main"),
    ]);
    assert_eq!(session_hash(&map, body), hash_of("main"));
    let map = headers(&[("x-claude-code-session-id", "generic")]);
    assert_eq!(session_hash(&map, body), hash_of("generic"));
    assert_eq!(session_hash(&HeaderMap::new(), body), hash_of("body"));
    assert_eq!(session_hash(&HeaderMap::new(), || None), None);
}

#[test]
fn only_session_id_headers_are_read() {
    for name in [
        "x-lumewarp-id",
        "x-request-id",
        "x-trace-id",
        "x-datadog-trace-id",
        "x-conversation-id",
        "x-id",
        "x--session-id",
        "x-sessionid",
        "x-mysession-id",
        "session-id",
        "x-session",
        "x-session-ids",
        "x-session_key-session-id",
        "ax-session-id",
    ] {
        let map = headers(&[(name, "value")]);
        assert_eq!(session_hash(&map, || None), None, "{name}");
    }
    for name in [
        "x-session-id",
        "x-a-session-id",
        "x-claude-code-session-id",
        "x-parent-session-id",
        "x-open-webui-2-session-id",
    ] {
        let map = headers(&[(name, "value")]);
        assert_eq!(session_hash(&map, || None), hash_of("value"), "{name}");
    }
}

#[test]
fn the_first_matching_header_in_request_order_wins() {
    // `HeaderMap` yields names in first-appearance order, also when a later
    // line repeats an earlier name and after enough names to grow the map.
    let mut values = vec![
        ("x-zulu-session-id", "zulu"),
        ("x-alpha-session-id", "alpha"),
    ];
    assert_eq!(session_hash(&headers(&values), || None), hash_of("zulu"));
    values.reverse();
    assert_eq!(session_hash(&headers(&values), || None), hash_of("alpha"));

    let names: Vec<String> = (0..64).map(|i| format!("x-h{i}-session-id")).collect();
    let mut map = HeaderMap::new();
    for name in &names {
        map.append(
            HeaderName::from_bytes(name.as_bytes()).unwrap(),
            HeaderValue::from_str(name).unwrap(),
        );
    }
    map.append("x-h0-session-id", HeaderValue::from_static("repeated"));
    let order: Vec<&str> = map.keys().map(HeaderName::as_str).collect();
    assert_eq!(order, names);
    assert_eq!(session_hash(&map, || None), hash_of("x-h0-session-id"));
}

#[test]
fn unusable_values_fall_through_to_the_next_candidate() {
    let longest = "s".repeat(MAX_SESSION_BYTES);
    let huge = "s".repeat(MAX_SESSION_BYTES + 1);
    for unusable in ["", huge.as_str()] {
        let map = headers(&[
            (SESSION_HEADER, unusable),
            ("x-first-session-id", unusable),
            ("x-second-session-id", "second"),
        ]);
        assert_eq!(session_hash(&map, || None), hash_of("second"));
        let map = headers(&[("x-first-session-id", unusable)]);
        assert_eq!(
            session_hash(&map, || Some(Cow::Borrowed("body"))),
            hash_of("body")
        );
        assert_eq!(session_hash(&map, || Some(Cow::Borrowed(unusable))), None);
    }
    let map = headers(&[("x-first-session-id", &longest)]);
    assert_eq!(session_hash(&map, || None), hash_of(&longest));
}

#[test]
fn overrides_expire_after_an_idle_ttl() {
    let overrides = Overrides::new(Config {
        max_entries: 4,
        ttl: Duration::from_secs(60),
    });
    let router = overrides.router_id("public");
    let name: Arc<str> = "public".into();
    overrides.remember(router, &name, 42, "b", 1_000);
    assert_eq!(overrides.lookup(router, 42, 1_000).as_deref(), Some("b"));
    assert_eq!(overrides.lookup(router, 42, 61_000), None);
    // A different session is a different entry.
    assert_eq!(overrides.lookup(router, 43, 1_000), None);
}

#[test]
fn merge_keeps_the_newest_expiry() {
    let overrides = Overrides::new(Config {
        max_entries: 16,
        ttl: Duration::from_secs(1),
    });
    let router = overrides.router_id("public");
    overrides.merge(router, 7, "b".into(), 2_000, 0);
    overrides.merge(router, 7, "c".into(), 1_000, 0);
    assert_eq!(overrides.lookup(router, 7, 0).as_deref(), Some("b"));
    overrides.merge(router, 7, "c".into(), 3_000, 0);
    assert_eq!(overrides.lookup(router, 7, 0).as_deref(), Some("c"));
}

#[test]
fn a_newer_remember_is_published_over_a_merged_override() {
    let overrides = Overrides::new(Config {
        max_entries: 16,
        ttl: Duration::from_secs(60),
    });
    let router = overrides.router_id("public");
    let name: Arc<str> = "public".into();
    // A peer's entry is newer than the local one, then a local move wins.
    overrides.merge(router, 7, "b".into(), 2_000, 0);
    overrides.remember(router, &name, 7, "c", 10_000);
    let pending = overrides.take_pending(8);
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0].model.as_ref(), "c");
    assert_eq!(pending[0].expires_ms, 70_000);
}

#[test]
fn the_table_is_bounded_per_shard() {
    let overrides = Overrides::new(Config {
        max_entries: SHARDS,
        ttl: Duration::from_secs(60),
    });
    let router = overrides.router_id("public");
    let name: Arc<str> = "public".into();
    for session in 0..(SHARDS as u64 * 4) {
        let model = format!("m{session}");
        overrides.remember(router, &name, session, &model, 1_000);
    }
    assert!(overrides.len() <= SHARDS, "{}", overrides.len());
}

#[test]
fn an_expired_remote_override_is_not_merged() {
    let overrides = Overrides::new(Config {
        max_entries: 16,
        ttl: Duration::from_secs(1),
    });
    let router = overrides.router_id("public");
    overrides.merge(router, 7, "b".into(), 2_000, 2_000);
    assert_eq!(overrides.len(), 0);
    assert_eq!(overrides.lookup(router, 7, 0), None);
}

#[test]
fn mixed_case_names_on_the_wire_are_read() {
    // hyper parses names with `HeaderName::from_bytes`, which lower-cases them.
    let mut map = HeaderMap::new();
    for (name, value) in [
        ("X-Request-Id", "per-request"),
        ("X-Claude-Code-Session-Id", "chat"),
    ] {
        map.append(
            HeaderName::from_bytes(name.as_bytes()).unwrap(),
            HeaderValue::from_static(value),
        );
    }
    assert_eq!(session_hash(&map, || None), hash_of("chat"));
}

#[test]
fn a_repeated_name_is_read_by_its_first_value_only() {
    // An unusable first value skips the name, not just the value.
    let map = headers(&[("x-session-id", ""), ("x-session-id", "s1")]);
    assert_eq!(session_hash(&map, || None), None);
    let map = headers(&[
        ("x-session-id", ""),
        ("x-session-id", "s1"),
        ("x-chat-session-id", "chat"),
    ]);
    assert_eq!(session_hash(&map, || None), hash_of("chat"));
}

#[test]
fn the_header_scan_does_not_allocate() {
    let map = headers(&[
        ("content-type", "application/json"),
        ("x-request-id", "per-request"),
        ("x-datadog-trace-id", "trace"),
        ("x-claude-code-session-id", "chat"),
    ]);
    let ((allocations, _), hash) = crate::test_alloc::count(|| session_hash(&map, || None));
    assert_eq!(hash, hash_of("chat"));
    assert_eq!(allocations, 0);
}
