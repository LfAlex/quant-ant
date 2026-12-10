-- 社区帖子图片（2026-11-29）：正文图/主帖图，前端展示缩略图与原图预览。
-- 幂等：可重复执行。淘股吧历史 raw 里已有图片路径，这里一并回填。

ALTER TABLE social_post ADD COLUMN IF NOT EXISTS images jsonb NOT NULL DEFAULT '[]'::jsonb;

UPDATE social_post AS p
SET images = backfill.images
FROM (
  SELECT sp.id,
         COALESCE(
           jsonb_agg(
             CASE
               WHEN value LIKE 'http%' THEN value
               ELSE 'https://image.tgb.cn/' || ltrim(value, '/')
             END
             ORDER BY ord
           ),
           '[]'::jsonb
         ) AS images
  FROM social_post sp
  CROSS JOIN LATERAL jsonb_array_elements_text(
    CASE
      WHEN jsonb_typeof(sp.raw->'tops'->'images') = 'string'
        THEN (sp.raw->'tops'->>'images')::jsonb
      ELSE '[]'::jsonb
    END
  ) WITH ORDINALITY AS t(value, ord)
  WHERE sp.platform = 'taoguba'
  GROUP BY sp.id
) AS backfill
WHERE p.id = backfill.id
  AND p.images = '[]'::jsonb;

UPDATE social_post AS p
SET images = backfill.images
FROM (
  SELECT sp.id,
         jsonb_agg(
           CASE
             WHEN value LIKE 'http%' THEN value
             ELSE 'https://image.tgb.cn/' || ltrim(value, '/')
           END
           ORDER BY ord
         ) AS images
  FROM social_post sp
  CROSS JOIN LATERAL jsonb_array_elements_text(
    CASE
      WHEN jsonb_typeof(sp.raw->'imgurl') = 'string'
        THEN (sp.raw->>'imgurl')::jsonb
      ELSE '[]'::jsonb
    END
  ) WITH ORDINALITY AS t(value, ord)
  WHERE sp.platform = 'taoguba'
  GROUP BY sp.id
) AS backfill
WHERE p.id = backfill.id
  AND p.images = '[]'::jsonb;
