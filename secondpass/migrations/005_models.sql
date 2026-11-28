CREATE TABLE models (
 project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
 id TEXT NOT NULL, provenance TEXT NOT NULL, license TEXT NOT NULL,
 artifact TEXT NOT NULL, training_dataset TEXT, training_config TEXT,
 parameters INTEGER, memory_gib REAL, created INTEGER NOT NULL,
 PRIMARY KEY(project,id)
);
