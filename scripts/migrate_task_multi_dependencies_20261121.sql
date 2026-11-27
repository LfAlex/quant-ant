\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS task_definition_dependency (
  definition_id            bigint NOT NULL REFERENCES task_definition(definition_id) ON DELETE CASCADE,
  dependency_definition_id bigint NOT NULL REFERENCES task_definition(definition_id),
  PRIMARY KEY (definition_id, dependency_definition_id)
);

CREATE TABLE IF NOT EXISTS task_run_dependency (
  task_id                  bigint NOT NULL REFERENCES task_run(task_id) ON DELETE CASCADE,
  dependency_definition_id bigint NOT NULL,
  PRIMARY KEY (task_id, dependency_definition_id)
);

INSERT INTO task_definition_dependency (definition_id, dependency_definition_id)
SELECT definition_id, depends_on_definition_id
FROM task_definition
WHERE depends_on_definition_id IS NOT NULL
ON CONFLICT DO NOTHING;

INSERT INTO task_run_dependency (task_id, dependency_definition_id)
SELECT task_id, depends_on_definition_id
FROM task_run
WHERE depends_on_definition_id IS NOT NULL
ON CONFLICT DO NOTHING;

ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS fk_task_definition_dependency;
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_depends_on_definition_id_fkey;
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_dependency_kind_check;
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_no_self_dependency;
ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_dependency_kind_check;
DROP INDEX IF EXISTS idx_task_definition_dependency;
DROP INDEX IF EXISTS idx_task_run_dependency;
ALTER TABLE task_definition DROP COLUMN IF EXISTS depends_on_definition_id;
ALTER TABLE task_run DROP COLUMN IF EXISTS depends_on_definition_id;

CREATE INDEX IF NOT EXISTS idx_task_definition_dependency
  ON task_definition_dependency(dependency_definition_id, definition_id);
CREATE INDEX IF NOT EXISTS idx_task_run_dependency
  ON task_run_dependency(dependency_definition_id, task_id);

COMMIT;
