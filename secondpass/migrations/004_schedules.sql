CREATE TABLE schedules (
 project TEXT NOT NULL, id TEXT NOT NULL, cluster TEXT NOT NULL, dataset TEXT NOT NULL,
 interval_seconds INTEGER NOT NULL, due INTEGER NOT NULL, last_run TEXT,
 last_error TEXT, PRIMARY KEY(project,id),
 FOREIGN KEY(project,cluster) REFERENCES clusters(project,id),
 FOREIGN KEY(project,dataset) REFERENCES datasets(project,id)
);
