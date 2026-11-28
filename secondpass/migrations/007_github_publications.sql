CREATE TABLE github_publications (
 project TEXT NOT NULL, experiment TEXT NOT NULL, repository TEXT NOT NULL COLLATE NOCASE,
 base TEXT NOT NULL, base_sha TEXT NOT NULL, head_sha TEXT NOT NULL, diff_sha256 TEXT NOT NULL,
 pull_number INTEGER, PRIMARY KEY(project,experiment,repository),
 FOREIGN KEY(project,experiment) REFERENCES experiments(project,id) ON DELETE CASCADE
);
ALTER TABLE schedules ADD COLUMN budget INTEGER NOT NULL DEFAULT 1000 CHECK(budget BETWEEN 1 AND 10000);
CREATE INDEX schedules_due ON schedules(due,id);
