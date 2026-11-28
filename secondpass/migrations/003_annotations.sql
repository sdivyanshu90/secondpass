CREATE TABLE annotations (
 project TEXT NOT NULL, trace TEXT NOT NULL, id TEXT NOT NULL,
 category TEXT NOT NULL, evidence TEXT NOT NULL, span TEXT, reviewer TEXT NOT NULL,
 created INTEGER NOT NULL, PRIMARY KEY(project,trace,id),
 FOREIGN KEY(project,trace) REFERENCES traces(project,id) ON DELETE CASCADE
);
