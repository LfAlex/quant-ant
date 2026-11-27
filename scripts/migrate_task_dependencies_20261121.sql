\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS depends_on_definition_id bigint;
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS fk_task_definition_dependency;
ALTER TABLE task_definition ADD CONSTRAINT fk_task_definition_dependency
  FOREIGN KEY (depends_on_definition_id) REFERENCES task_definition(definition_id);
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_dependency_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_dependency_kind_check
  CHECK (depends_on_definition_id IS NULL OR kind = 'daily_pipeline');
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_no_self_dependency;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_no_self_dependency
  CHECK (depends_on_definition_id IS NULL OR depends_on_definition_id <> definition_id);

ALTER TABLE task_run ADD COLUMN IF NOT EXISTS depends_on_definition_id bigint;
ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_dependency_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_dependency_kind_check
  CHECK (depends_on_definition_id IS NULL OR kind = 'daily_pipeline');

CREATE INDEX IF NOT EXISTS idx_task_definition_dependency
  ON task_definition(depends_on_definition_id)
  WHERE depends_on_definition_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_run_dependency
  ON task_run(depends_on_definition_id, task_id)
  WHERE depends_on_definition_id IS NOT NULL;

COMMIT;
