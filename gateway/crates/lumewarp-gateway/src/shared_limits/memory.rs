//! In-memory store for unit tests.
//!
//! It mirrors the Redis script's semantics (per-minute per-gateway counts and
//! gateway counts) without a server, and shares state through a [`MemoryHub`]
//! so several stores can act as several gateways.

use std::{
    collections::{HashMap, HashSet},
    sync::{Arc, Mutex},
};

use crate::{
    budget,
    ratelimit::{ScopeCounts, ScopeView},
};

use super::{Error, Store};

#[derive(Clone, Default)]
pub struct MemoryHub {
    state: Arc<Mutex<State>>,
}

#[derive(Default)]
struct State {
    /// `(namespace, scope, dimension, minute)` -> gateway -> count.
    counts: HashMap<(String, String, &'static str, u64), HashMap<String, i64>>,
    /// `(namespace, window end, scope)` -> lineage -> value.
    budgets: HashMap<(String, i64, String), HashMap<String, String>>,
    failing: bool,
}

impl MemoryHub {
    pub fn store(&self, namespace: &str, gateway: &str) -> MemoryStore {
        MemoryStore {
            hub: self.clone(),
            namespace: namespace.to_owned(),
            gateway: gateway.to_owned(),
        }
    }

    /// Makes the next syncs fail without touching the state, so the retry
    /// path can be exercised.
    pub fn fail(&self, failing: bool) {
        self.state.lock().unwrap().failing = failing;
    }
}

#[derive(Clone)]
pub struct MemoryStore {
    hub: MemoryHub,
    namespace: String,
    gateway: String,
}

impl Store for MemoryStore {
    async fn sync(&self, batch: &[ScopeCounts]) -> Result<Vec<ScopeView>, Error> {
        self.sync_inner(batch)
    }

    async fn budget_sync(
        &self,
        lineage: &str,
        batch: &[budget::Publish],
    ) -> Result<Vec<budget::View>, Error> {
        let mut state = self.hub.state.lock().unwrap();
        if state.failing {
            return Err(Error::connect("in-memory store is failing"));
        }
        let mut views = Vec::with_capacity(batch.len());
        for item in batch {
            let hash = state
                .budgets
                .entry((
                    self.namespace.clone(),
                    item.window_end_ms,
                    item.id.to_string(),
                ))
                .or_default();
            if item.write {
                hash.insert(lineage.to_owned(), item.value.clone());
            }
            views.push(budget::View {
                id: item.id.clone(),
                fields: hash
                    .iter()
                    .filter(|(field, _)| field.as_str() != lineage)
                    .map(|(f, v)| (f.clone(), v.clone()))
                    .collect(),
            });
        }
        Ok(views)
    }
}

impl MemoryStore {
    fn sync_inner(&self, batch: &[ScopeCounts]) -> Result<Vec<ScopeView>, Error> {
        let mut state = self.hub.state.lock().unwrap();
        if state.failing {
            return Err(Error::connect("in-memory store is failing"));
        }
        if batch.is_empty() {
            return Ok(Vec::new());
        }
        for counts in batch {
            let scope = counts.id.to_string();
            if counts.write {
                // Absolute values: a retried batch overwrites, never adds.
                let prev_minute = counts.minute.saturating_sub(1);
                for (dimension, minute, value) in [
                    ("r", prev_minute, counts.rpm_prev),
                    ("r", counts.minute, counts.rpm_cur),
                    ("t", prev_minute, counts.tpm_prev),
                    ("t", counts.minute, counts.tpm_cur),
                ] {
                    state
                        .counts
                        .entry((self.namespace.clone(), scope.clone(), dimension, minute))
                        .or_default()
                        .insert(
                            self.gateway.clone(),
                            i64::try_from(value).unwrap_or(i64::MAX),
                        );
                }
            }
        }
        let views = batch
            .iter()
            .map(|counts| self.view(&state, counts))
            .collect();
        Ok(views)
    }

    fn view(&self, state: &State, counts: &ScopeCounts) -> ScopeView {
        let scope = counts.id.to_string();
        let prev_minute = counts.minute.saturating_sub(1);
        let totals = |dimension: &'static str| {
            let role = |minute: u64| {
                state
                    .counts
                    .get(&(self.namespace.clone(), scope.clone(), dimension, minute))
                    .map(|per| {
                        per.iter()
                            .filter(|(gateway, count)| *gateway != &self.gateway && **count > 0)
                            .fold(0u64, |total, (_, count)| {
                                total.saturating_add(u64::try_from(*count).unwrap_or(0))
                            })
                    })
                    .unwrap_or(0)
            };
            let mut seen = HashSet::new();
            let mut gateways = 0u32;
            for minute in [prev_minute, counts.minute] {
                if let Some(per) =
                    state
                        .counts
                        .get(&(self.namespace.clone(), scope.clone(), dimension, minute))
                {
                    for (gateway, count) in per {
                        if *count > 0 && seen.insert(gateway.clone()) {
                            gateways += 1;
                        }
                    }
                }
            }
            (role(prev_minute), role(counts.minute), gateways)
        };
        let (rpm_prev, rpm_cur, rpm_gateways) = totals("r");
        let (tpm_prev, tpm_cur, tpm_gateways) = totals("t");

        ScopeView {
            id: counts.id.clone(),
            minute: counts.minute,
            rpm_prev,
            rpm_cur,
            tpm_prev,
            tpm_cur,
            rpm_gateways,
            tpm_gateways,
        }
    }
}
