CREATE TABLE projects (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, retention_days INTEGER NOT NULL DEFAULT 30,
 redact_pii INTEGER NOT NULL DEFAULT 1, settings TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE credentials (
 digest TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
 scope TEXT NOT NULL CHECK(scope IN ('review','ingest'))
);
CREATE TABLE traces (
 project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, id TEXT NOT NULL,
 session TEXT NOT NULL, agent TEXT NOT NULL, recorded INTEGER NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(project,id)
);
CREATE INDEX trace_timeline ON traces(project,recorded DESC,id);
CREATE INDEX trace_session ON traces(project,session);
CREATE TABLE clusters (
 project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, id TEXT NOT NULL,
 category TEXT NOT NULL, agent TEXT NOT NULL, intent TEXT NOT NULL, tool TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'open', PRIMARY KEY(project,id)
);
CREATE TABLE findings (
 project TEXT NOT NULL, trace TEXT NOT NULL, cluster TEXT NOT NULL, body TEXT NOT NULL,
 PRIMARY KEY(project,trace,cluster),
 FOREIGN KEY(project,trace) REFERENCES traces(project,id) ON DELETE CASCADE,
 FOREIGN KEY(project,cluster) REFERENCES clusters(project,id) ON DELETE CASCADE
);
CREATE INDEX finding_cluster ON findings(project,cluster);
CREATE TABLE datasets (
 project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, id TEXT NOT NULL,
 created INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(project,id)
);
CREATE TABLE artifacts (
 project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, version INTEGER NOT NULL,
 body TEXT NOT NULL, PRIMARY KEY(project,version)
);
CREATE TABLE experiments (
 project TEXT NOT NULL, id TEXT NOT NULL, cluster TEXT NOT NULL, dataset TEXT NOT NULL,
 baseline INTEGER NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL, report TEXT NOT NULL,
 PRIMARY KEY(project,id),
 FOREIGN KEY(project,dataset) REFERENCES datasets(project,id),
 FOREIGN KEY(project,cluster) REFERENCES clusters(project,id)
);
CREATE TABLE final_checks (
 project TEXT NOT NULL, dataset TEXT NOT NULL, experiment TEXT NOT NULL,
 PRIMARY KEY(project,dataset), FOREIGN KEY(project,experiment) REFERENCES experiments(project,id)
);
CREATE TABLE training (
 project TEXT NOT NULL, trace TEXT NOT NULL, target TEXT NOT NULL, license TEXT NOT NULL,
 PRIMARY KEY(project,trace), FOREIGN KEY(project,trace) REFERENCES traces(project,id) ON DELETE CASCADE
);
CREATE TABLE audit (
 seq INTEGER PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
 at INTEGER NOT NULL, action TEXT NOT NULL, subject TEXT NOT NULL
);
