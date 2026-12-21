-- Upload-fed generations have a layout identity and no corpus inputs.
-- The runner may see this migration again under a renumbered stem.

ALTER TABLE index_generations DROP CONSTRAINT IF EXISTS index_generations_collection_check;
ALTER TABLE index_generations ADD CONSTRAINT index_generations_collection_check
    CHECK (collection IN ('caselaw', 'matters'));

ALTER TABLE index_generations DROP CONSTRAINT IF EXISTS index_generations_gen_id_check;
ALTER TABLE index_generations ADD CONSTRAINT index_generations_gen_id_check CHECK (
    octet_length(gen_id) < 255 AND (
        (collection = 'caselaw' AND
         gen_id ~ '^(caselaw)__corpus-[0-9]{4}-[0-9]{2}-[0-9]{2}__[a-z0-9]+(?:-[a-z0-9]+)*(?:__sample)?$')
        OR
        (collection = 'matters' AND
         gen_id ~ '^(matters)__m[1-9][0-9]*__[a-z0-9]+(?:-[a-z0-9]+)*$')
    )
);

-- Find the original unnamed membership check by its two referenced columns.
-- The replacement references collection and pipeline as well.
DO $migration$
DECLARE
    old_check text;
BEGIN
    SELECT conname INTO old_check FROM pg_constraint
    WHERE conrelid = 'public.index_generations'::regclass AND contype = 'c'
      AND cardinality(conkey) = 2
      AND conkey @> ARRAY(
          SELECT attnum FROM pg_attribute
          WHERE attrelid = 'public.index_generations'::regclass
            AND attname IN ('corpus_lockfile', 'lockfiles')
      );
    IF FOUND THEN
        EXECUTE format('ALTER TABLE public.index_generations DROP CONSTRAINT IF EXISTS %I', old_check);
    END IF;
END
$migration$;

ALTER TABLE index_generations ALTER COLUMN corpus_lockfile DROP NOT NULL;
ALTER TABLE index_generations ALTER COLUMN pipeline DROP NOT NULL;
ALTER TABLE index_generations DROP CONSTRAINT IF EXISTS index_generations_inputs_check;
ALTER TABLE index_generations ADD CONSTRAINT index_generations_inputs_check CHECK (
    (collection = 'matters' AND corpus_lockfile IS NULL AND pipeline IS NULL
        AND cardinality(lockfiles) = 0)
    OR
    (collection = 'caselaw' AND corpus_lockfile IS NOT NULL AND pipeline IS NOT NULL
        AND cardinality(lockfiles) > 0 AND lockfiles @> ARRAY[corpus_lockfile])
);
