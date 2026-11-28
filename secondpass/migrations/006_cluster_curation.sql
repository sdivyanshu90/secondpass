CREATE TABLE cluster_redirects (
 project TEXT NOT NULL, source TEXT NOT NULL, target TEXT NOT NULL,
 PRIMARY KEY(project,source), CHECK(source <> target),
 FOREIGN KEY(project,source) REFERENCES clusters(project,id) ON DELETE CASCADE,
 FOREIGN KEY(project,target) REFERENCES clusters(project,id) ON DELETE CASCADE
);
CREATE TABLE cluster_assignments (
 project TEXT NOT NULL, trace TEXT NOT NULL, origin TEXT NOT NULL, target TEXT NOT NULL,
 PRIMARY KEY(project,trace,origin),
 FOREIGN KEY(project,trace) REFERENCES traces(project,id) ON DELETE CASCADE,
 FOREIGN KEY(project,target) REFERENCES clusters(project,id) ON DELETE CASCADE
);
CREATE INDEX redirect_destination ON cluster_redirects(project,target);
CREATE INDEX assignment_destination ON cluster_assignments(project,target);
