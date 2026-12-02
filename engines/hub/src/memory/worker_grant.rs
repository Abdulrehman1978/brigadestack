//! Read-only memory grants for admitted local worker attempts.
use super::{Conn, Credential, Reply, Store, auth, error, ids, reads, search};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use rusqlite::{Connection, OpenFlags, OptionalExtension, TransactionBehavior, params};
use serde_json::{Map, Value as Json, json};
use std::time::{Duration, Instant};

pub const PREFIX: &str = "brw.";

fn refused() -> Reply {
    error(
        403,
        "worker_memory_refused",
        "worker memory authority is unavailable",
    )
}

fn unavailable() -> Reply {
    error(
        503,
        "worker_memory_unavailable",
        "worker memory authority could not be checked",
    )
}

fn field<'a>(map: &'a Map<String, Json>, name: &str) -> Option<&'a str> {
    map.get(name)?.as_str().filter(|v| {
        !v.is_empty()
            && v.len() <= 128
            && v.bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._:-".contains(&c))
    })
}

fn policy_allows(db: &Connection, node: &str, repo: &str) -> rusqlite::Result<bool> {
    let policy = super::ops::Authority::read(&Conn(db))?.policy_document;
    Ok(policy["memory"]["local_worker_reads"][node]["repositories"]
        .as_array()
        .is_some_and(|repos| repos.iter().any(|v| v.as_str() == Some(repo))))
}

struct Admission {
    id: String,
    node: String,
    generation: String,
    repo: String,
    attempt: String,
    deadline: i64,
    ended: Option<i64>,
    issued: Option<i64>,
    expires: Option<i64>,
}

impl Admission {
    fn load(db: &Connection, key: &str, worker: bool) -> rusqlite::Result<Option<Self>> {
        let column = if worker {
            "grant_digest"
        } else {
            "admission_id"
        };
        db.query_row(
            &format!("SELECT admission_id,node_id,generation,repo,attempt_id,deadline_ms,ended_ms,issued_ms,expires_ms FROM worker_memory_admissions WHERE {column}=?1"),
            [key],
            |r| Ok(Self {
                id:r.get(0)?, node:r.get(1)?, generation:r.get(2)?, repo:r.get(3)?,
                attempt:r.get(4)?, deadline:r.get(5)?, ended:r.get(6)?,
                issued:r.get(7)?, expires:r.get(8)?,
            }),
        ).optional()
    }

    fn live(&self, db: &Connection, now: i64) -> rusqlite::Result<bool> {
        if self.ended.is_some() || self.deadline <= now || self.expires.is_some_and(|t| t <= now) {
            return Ok(false);
        }
        let live: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM worker_memory_admissions a
             JOIN nodes n ON n.node_id=a.node_id AND n.created_at=a.enrolled_at
               AND n.token_sha256=a.generation AND n.revoked_at IS NULL
             JOIN fleet_route_decisions d ON d.decision_id=a.decision_id
             JOIN fleet_reservations r ON r.reservation_id=d.reservation_id AND r.decision_id=d.decision_id
             JOIN fleet_policy_meta m ON m.singleton=1 AND m.current_revision>=d.policy_version
             WHERE a.admission_id=?1 AND r.state='active'
               AND CAST((julianday(r.expires_at)-2440587.5)*86400000 AS INTEGER)>?2
               AND m.current_revision-d.policy_version+1=(
                 SELECT count(*) FROM fleet_policy_revisions p
                 WHERE p.revision BETWEEN d.policy_version AND m.current_revision
                   AND EXISTS (SELECT 1
                     FROM json_each(p.document, '$.memory.local_worker_reads') delegated
                     JOIN json_each(delegated.value, '$.repositories') repo
                     WHERE delegated.key=a.node_id AND repo.value=a.repo)))",
            params![self.id, now], |r| r.get(0),
        )?;
        Ok(live)
    }

    fn audit(&self, reason: &str, now: i64) {
        let attempt = self
            .attempt
            .rsplit_once(':')
            .and_then(|(_, value)| value.parse::<u64>().ok());
        eprintln!(
            "worker_memory grant={} run=[redacted] attempt={attempt:?} time_ms={} reason={}",
            self.id, now, reason
        );
    }
}

fn dispatch_fields(map: &Map<String, Json>) -> Option<(&str, &str, &str, &str)> {
    let decision = field(map, "decision_id")?;
    let run = field(map, "run_id")?;
    let seat = field(map, "seat")?;
    let attempt = field(map, "attempt_id")?;
    let number = attempt.parse::<u64>().ok()?;
    (map.len() == 5 && !seat.contains(':') && number > 0 && number.to_string() == attempt)
        .then_some((decision, run, seat, attempt))
}

fn admit(
    db: &Connection,
    node: &str,
    digest: &str,
    map: &Map<String, Json>,
    now: i64,
) -> rusqlite::Result<Reply> {
    let Some((decision, run, seat, attempt)) = dispatch_fields(map) else {
        return Ok(refused());
    };
    let session = format!("{run}:{seat}:{attempt}");
    let attempt = format!("{seat}:{attempt}");
    let found: Option<(String, String, i64)> = db.query_row(
        "SELECT d.repo_identity, n.created_at,
                CAST((julianday(r.expires_at)-2440587.5)*86400000 AS INTEGER)
         FROM fleet_route_decisions d
         JOIN fleet_reservations r ON r.reservation_id=d.reservation_id AND r.decision_id=d.decision_id
         JOIN nodes n ON n.node_id=r.node_id AND n.node_id=d.origin_node AND n.node_id=r.origin_node
         JOIN fleet_policy_meta m ON m.current_revision=d.policy_version AND m.singleton=1
         WHERE d.decision_id=?1 AND n.node_id=?2 AND n.token_sha256=?3 AND n.revoked_at IS NULL
           AND d.consumer='brigade-run' AND r.state='active' AND d.session_id=r.session_id
           AND d.selected_machine=r.machine AND d.repo_identity IS NOT NULL
           AND d.session_id=?4 AND d.selected_seat=?5 AND r.seat=?5",
        params![decision,node,digest,session,seat], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    ).optional()?;
    let Some((repo, enrolled, deadline)) = found else {
        return Ok(refused());
    };
    if deadline <= now
        || !ids::valid_scope(&format!("repo:{repo}"))
        || !policy_allows(db, node, &repo)?
    {
        return Ok(refused());
    }
    if let Some(id) = db.query_row(
        "SELECT admission_id FROM worker_memory_admissions WHERE decision_id=?1 AND attempt_id=?2
          AND generation=?3 AND ended_ms IS NULL",
        params![decision,attempt,digest], |r| r.get::<_,String>(0),
    ).optional()? {
        return Ok(Reply::new(200, json!({"admission_id":id})));
    }
    let pending: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM worker_memory_admissions WHERE decision_id=?4 OR
         (run_id=?1 AND node_id=?2 AND (ended_ms IS NULL OR attempt_id=?3)))",
        params![run, node, attempt, decision],
        |r| r.get(0),
    )?;
    if pending {
        return Ok(refused());
    }
    let id = ids::mint(now);
    db.execute(
        "INSERT INTO worker_memory_admissions
         (admission_id,decision_id,run_id,attempt_id,node_id,enrolled_at,generation,repo,deadline_ms,created_ms)
         VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
        params![id,decision,run,attempt,node,enrolled,digest,repo,deadline,now],
    )?;
    Ok(Reply::new(201, json!({"admission_id":id})))
}

fn cleanup_dispatch(
    db: &Connection,
    credential: &Credential,
    map: &Map<String, Json>,
    now: i64,
) -> rusqlite::Result<Reply> {
    let Credential::Node { id: node, digest } = credential else {
        return Ok(refused());
    };
    let Some((decision, run, seat, attempt)) = dispatch_fields(map) else {
        return Ok(refused());
    };
    let owned: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM fleet_route_decisions d
         JOIN fleet_reservations r ON r.reservation_id=d.reservation_id AND r.decision_id=d.decision_id
         JOIN nodes n ON n.node_id=d.origin_node AND n.node_id=r.origin_node AND n.node_id=r.node_id
         WHERE d.decision_id=?1 AND n.node_id=?2 AND n.token_sha256=?3 AND n.revoked_at IS NULL
           AND d.consumer='brigade-run' AND d.session_id=?4 AND r.session_id=d.session_id
           AND d.selected_machine=r.machine AND d.selected_seat=?5 AND r.seat=?5)",
        params![decision,node,digest,format!("{run}:{seat}:{attempt}"),seat], |row| row.get(0),
    )?;
    if !owned {
        return Ok(refused());
    }
    db.execute(
        "UPDATE worker_memory_admissions SET ended_ms=COALESCE(ended_ms,?2) WHERE decision_id=?1",
        params![decision, now],
    )?;
    release_decision(db, decision)?;
    Ok(Reply::new(
        200,
        json!({"status":"invalidated","decision_id":decision}),
    ))
}

fn release_decision(db: &Connection, decision: &str) -> rusqlite::Result<()> {
    db.execute(
        "UPDATE fleet_reservations SET state='released' WHERE decision_id=?1",
        [decision],
    )?;
    db.execute(
        "UPDATE fleet_dispatch_intents SET state='released' WHERE decision_id=?1",
        [decision],
    )?;
    Ok(())
}

fn supervise(
    db: &Connection,
    credential: &Credential,
    map: &Map<String, Json>,
    now: i64,
    action: &str,
) -> rusqlite::Result<Reply> {
    if action == "worker_admit" {
        return match credential {
            Credential::Node { id, digest } => admit(db, id, digest, map, now),
            _ => Ok(refused()),
        };
    }
    if action == "worker_cleanup" && map.contains_key("decision_id") {
        return cleanup_dispatch(db, credential, map, now);
    }
    let Some(id) = field(map, "admission_id") else {
        return Ok(refused());
    };
    if map.len() != 2 {
        return Ok(refused());
    }
    let Some(admission) = Admission::load(db, id, false)? else {
        return Ok(refused());
    };
    let current_generation = match credential {
        Credential::Admin if action == "worker_cleanup" => None,
        Credential::Node { id: node, digest } => {
            let live_node: bool = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM nodes n JOIN worker_memory_admissions a
                   ON a.node_id=n.node_id AND a.enrolled_at=n.created_at
                 WHERE a.admission_id=?1 AND n.node_id=?2 AND n.token_sha256=?3 AND n.revoked_at IS NULL)",
                params![id, node, digest],
                |r| r.get(0),
            )?;
            if !live_node {
                return Ok(refused());
            }
            Some(digest)
        }
        _ => return Ok(refused()),
    };
    if action == "worker_cleanup" {
        db.execute("UPDATE worker_memory_admissions SET ended_ms=COALESCE(ended_ms,?2) WHERE admission_id=?1", params![id,now])?;
        let decision: String = db.query_row(
            "SELECT decision_id FROM worker_memory_admissions WHERE admission_id=?1",
            [id],
            |row| row.get(0),
        )?;
        release_decision(db, &decision)?;
        return Ok(Reply::new(
            200,
            json!({"status":"invalidated","admission_id":id}),
        ));
    }
    if current_generation != Some(&admission.generation) || !admission.live(db, now)? {
        return Ok(refused());
    }
    if admission.issued.is_some() {
        return Ok(Reply::new(
            200,
            json!({"status":"issued","admission_id":id}),
        ));
    }
    let mut entropy = [0u8; 32];
    if crate::platform::random_bytes(&mut entropy).is_err() {
        return Ok(unavailable());
    }
    let token = format!("{PREFIX}{}", URL_SAFE_NO_PAD.encode(entropy));
    db.execute(
        "UPDATE worker_memory_admissions SET grant_digest=?2, issued_ms=?3, expires_ms=?4
         WHERE admission_id=?1",
        params![
            id,
            ids::sha256_hex(token.as_bytes()),
            now,
            admission.deadline.min(now + 3_600_000)
        ],
    )?;
    Ok(Reply::new(
        201,
        json!({"status":"issued","admission_id":id,"bearer":token}),
    ))
}

impl Store {
    pub(super) async fn worker_action(
        &self,
        credential: &Credential,
        mut map: Map<String, Json>,
    ) -> Reply {
        let Some(action) = map.get("action").and_then(Json::as_str).map(str::to_owned) else {
            return refused();
        };
        let worker = matches!(credential, Credential::Worker { .. });
        if worker && !matches!(action.as_str(), "search" | "card") {
            return refused();
        }
        // Bound the number of queued tasks that can hold the authority lock.
        let Ok(_turn) = tokio::time::timeout(Duration::from_secs(2), self.worker_turn.lock()).await
        else {
            return unavailable();
        };
        let key = credential.clone();
        let hub = self.worker_hub_path.clone();
        let memory = self.memory_path.clone();
        let clock = self.clock.clone();
        let snapshot = self.index.current();
        let scanner = self.scanner.clone();
        let result = tokio::task::spawn_blocking(move || -> rusqlite::Result<Reply> {
            let mut db = Connection::open_with_flags(hub, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
            db.busy_timeout(Duration::from_millis(250))?;
            let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
            let now = clock.now_ms();
            if !worker {
                let reply = supervise(&tx, &key, &map, now, &action)?;
                let reason = match (action.as_str(), reply.status) {
                    ("worker_issue", 201) => Some("issued"),
                    ("worker_cleanup", 200) => Some("ended"),
                    _ => None,
                };
                let audit = if let Some(reason) = reason {
                    let id = if let Some(id) = field(&map, "admission_id") {
                        Some(id.to_owned())
                    } else if let Some(decision) = field(&map, "decision_id") {
                        tx.query_row(
                            "SELECT admission_id FROM worker_memory_admissions WHERE decision_id=?1",
                            [decision],
                            |row| row.get::<_, String>(0),
                        ).optional()?
                    } else {
                        None
                    };
                    match id {
                        Some(id) => Admission::load(&tx, &id, false)?.map(|admission| (admission, reason)),
                        None => None,
                    }
                } else {
                    None
                };
                tx.commit()?;
                if let Some((admission, reason)) = audit {
                    admission.audit(reason, now);
                }
                return Ok(reply);
            }
            let Credential::Worker { digest } = key else {
                return Ok(refused());
            };
            let Some(admission) = Admission::load(&tx, &digest, true)? else {
                return Ok(refused());
            };
            if !admission.live(&tx, now)? {
                return Ok(refused());
            }
            // The Hub write reservation fences revocation and policy changes
            // for the lifetime of this single read-only memory snapshot.
            let mut cards = Connection::open_with_flags(memory, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            let deadline = Instant::now() + Duration::from_secs(2);
            cards.progress_handler(1000, Some(move || Instant::now() >= deadline))?;
            let cards = cards.transaction()?;
            let scope = format!("repo:{}", admission.repo);
            let node = Credential::Node {
                id: admission.node.clone(),
                digest: admission.generation.clone(),
            };
            if super::verifier::check(&Conn(&cards), &node)?.is_some()
                || !auth::has_right(&Conn(&cards), &node, Some(&scope), "read")?
            {
                return Ok(refused());
            }
            let reply = if action == "search" {
                if map
                    .keys()
                    .any(|k| !["action", "query", "limit", "scopes"].contains(&k.as_str()))
                    || map.get("scopes").is_some_and(|v| *v != json!([scope]))
                {
                    return Ok(refused());
                }
                map.insert("scopes".into(), json!([scope]));
                let request = match search::parse(&map) {
                    Ok(r) => r,
                    Err(e) => return Ok(e),
                };
                let reply =
                    search::run(&Conn(&cards), &node, &request, &snapshot, scanner.as_ref())?;
                if reply.status == 200
                    && !reply.body["matches"].as_array().is_some_and(|rows| {
                        rows.iter().all(|row| row["scope"].as_str() == Some(&scope))
                    })
                {
                    return Ok(refused());
                }
                reply
            } else {
                if map.keys().any(|k| {
                    !["action", "card_id", "scope", "revision", "offset"].contains(&k.as_str())
                }) || map.get("scope").is_some_and(|v| v.as_str() != Some(&scope))
                {
                    return Ok(refused());
                }
                map.insert("scope".into(), json!(scope));
                let reply = reads(
                    &Conn(&cards),
                    &node,
                    "card",
                    &map,
                    now,
                    scanner.describe(),
                    snapshot.indexed_seq,
                )?;
                if reply.status == 200 && reply.body["card"]["scope"].as_str() != Some(&scope) {
                    return Ok(refused());
                }
                reply
            };
            if !admission.live(&tx, clock.now_ms())? {
                return Ok(refused());
            }
            Ok(reply)
        })
        .await;
        match result {
            Ok(Ok(reply)) => reply,
            _ => unavailable(),
        }
    }
}
