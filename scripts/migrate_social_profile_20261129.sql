-- 2026-11-29 同花顺主页地址纠偏
--
-- 旧的 `https://t.10jqka.com.cn/{uid}/` 现在渲染的是「同顺号创作平台」，
-- 不是社区个人主页；正确的社区主页按数字 uid 拼：
-- https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid={uid}
--
-- 先清掉旧地址，再给数字作者补齐社区个人页；已有 user_code 主页保持不变。

UPDATE social_author
SET profile_url = ''
WHERE platform = 'ths'
  AND profile_url LIKE 'https://t.10jqka.com.cn/%'
  AND profile_url NOT LIKE 'https://t.10jqka.com.cn/lgt/community/%';

UPDATE social_watch
SET profile_url = ''
WHERE platform = 'ths'
  AND profile_url LIKE 'https://t.10jqka.com.cn/%'
  AND profile_url NOT LIKE 'https://t.10jqka.com.cn/lgt/community/%';

UPDATE social_author
SET profile_url = 'https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid='
                 || author_id
WHERE platform = 'ths'
  AND profile_url = ''
  AND author_id ~ '^[0-9]+$';

UPDATE social_watch
SET profile_url = 'https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid='
                 || author_id
WHERE platform = 'ths'
  AND profile_url = ''
  AND author_id ~ '^[0-9]+$';
