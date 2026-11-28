CREATE TABLE judgments (
 id TEXT PRIMARY KEY,
 project TEXT NOT NULL, trace TEXT NOT NULL, revision TEXT NOT NULL,
 created INTEGER NOT NULL, model TEXT NOT NULL, endpoint_origin TEXT NOT NULL,
 evaluator TEXT NOT NULL, rubric_version TEXT NOT NULL, rubric_sha256 TEXT NOT NULL,
 verdict TEXT NOT NULL CHECK(verdict IN ('pass','fail','abstain')),
 confidence REAL, message_index INTEGER, evidence TEXT NOT NULL, reason TEXT NOT NULL,
 CHECK((verdict='abstain' AND confidence IS NULL AND message_index IS NULL AND evidence='')
       OR (verdict IN ('pass','fail') AND confidence IS NOT NULL AND confidence BETWEEN 0 AND 1
           AND message_index IS NOT NULL AND message_index>=0 AND length(evidence)>0)),
 FOREIGN KEY(project,trace) REFERENCES traces(project,id) ON DELETE CASCADE
);
CREATE INDEX judgments_trace ON judgments(project,trace,created,id);
