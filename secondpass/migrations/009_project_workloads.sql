ALTER TABLE projects ADD COLUMN workload TEXT NOT NULL DEFAULT 'support'
 CHECK(workload IN ('support','booking'));
