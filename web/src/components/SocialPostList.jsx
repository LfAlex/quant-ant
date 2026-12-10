import { useState } from "react";
import { Button, Empty, Image, Pagination, Space, Tag, Typography } from "antd";
import StockLink from "./StockLink.jsx";

const { Paragraph, Text } = Typography;

const PLATFORM_LABEL = { taoguba: "淘股吧", ths: "同花顺" };
const POST_TAG_COLORS = { 复盘: "blue", 实盘讨论: "orange" };
const TGB_IMAGE_HOST = "image.tgb.cn";

// 淘股吧原图直连 403，站内只开放 _60wh/_760w/_max 三个派生尺寸。
export function socialImageUrl(url, variant = "760w") {
  if (!url) return url;
  if (!url.includes(TGB_IMAGE_HOST)) return url;
  if (/_(?:60wh|760w|max)\.png$/.test(url)) return url;
  return `${url}_${variant}.png`;
}

function formatTime(value) {
  return value ? String(value).slice(0, 16).replace("T", " ") : "";
}

const TAG_LINE_RE = /^(\s*\$[^$\n]{1,32}\(\d{6}\)\$\s*)+$/;

// 列表正文常把标题原样重复一遍（前面还可能挂股票标签），展示时去掉这段。
export function bodyWithoutTitle(body, title) {
  const text = String(body || "").trim();
  const heading = String(title || "").trim();
  if (!text || !heading) return text;
  const lines = text.split("\n");
  let index = 0;
  while (index < lines.length && TAG_LINE_RE.test(lines[index])) index += 1;
  if (index < lines.length && lines[index].trim() === heading) {
    index += 1;
  } else if (index < lines.length && lines[index].includes(heading)) {
    lines[index] = lines[index]
      .replace(heading, "")
      .replace(/^\s*(\$[^$\n]{1,32}\(\d{6}\)\$\s*)+/, "")
      .trim();
    if (!lines[index]) index += 1;
  }
  return lines.slice(index).join("\n").trim() || text;
}

function PostImages({ images }) {
  const list = Array.isArray(images) ? images.filter(Boolean) : [];
  if (!list.length) return null;
  return (
    <Image.PreviewGroup>
      <div className="social-post-images">
        {list.map((url, index) => (
          <Image
            key={`${url}-${index}`}
            className="social-post-thumb"
            src={socialImageUrl(url, "760w")}
            preview={{ src: socialImageUrl(url, "max") }}
            alt={`帖子图片 ${index + 1}`}
            width={112}
            height={112}
            style={{ objectFit: "cover", borderRadius: 6 }}
          />
        ))}
      </div>
    </Image.PreviewGroup>
  );
}

function PostComments({ post, state }) {
  if (!state || state.loading) return <Text type="secondary">评论加载中…</Text>;
  return (
    <div className="social-post-comments">
      {state.items.length === 0 ? (
        <Text type="secondary">{state.error || "暂无已入库评论"}</Text>
      ) : (
        state.items.map((comment) => (
          <div key={comment.id || comment.comment_key} className="social-post-comment">
            <Text strong>{comment.author_name || comment.author_id}</Text>
            <Text type="secondary" style={{ marginLeft: 8 }}>
              {formatTime(comment.published_at) || "时间未知"}
            </Text>
            <div style={{ whiteSpace: "pre-wrap" }}>{comment.content}</div>
          </div>
        ))
      )}
      {post.reply_count ? (
        <a href={post.url} target="_blank" rel="noreferrer">
          在原文查看全部 {post.reply_count} 条回复
        </a>
      ) : null}
    </div>
  );
}

export default function SocialPostList({
  posts = [],
  comments = {},
  loadComments,
  emptyText = "暂无讨论",
  pageSize = 10,
}) {
  const [expanded, setExpanded] = useState(() => new Set());
  const [page, setPage] = useState(1);

  if (posts.length === 0) return <Empty description={emptyText} />;

  const pageCount = Math.max(1, Math.ceil(posts.length / pageSize));
  const currentPage = Math.min(page, pageCount);
  const visible = posts.slice((currentPage - 1) * pageSize, currentPage * pageSize);

  const toggle = (post) => {
    const key = `${post.platform}:${post.post_id}`;
    const open = expanded.has(key);
    if (!open && loadComments) loadComments(post);
    setExpanded((prev) => {
      const next = new Set(prev);
      if (open) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  return (
    <div className="social-post-list">
      {visible.map((post) => {
        const key = `${post.platform}:${post.post_id}`;
        const open = expanded.has(key);
        const body = String(post.body || "").trim();
        const title = String(post.title || "").trim();
        const displayBody = bodyWithoutTitle(body, title);
        return (
          <div className="social-post" key={key}>
            <div className="social-post-meta">
              <Text strong>{post.author_name || post.author_id || "匿名作者"}</Text>
              <Text type="secondary">{formatTime(post.published_at)}</Text>
              <Tag>{PLATFORM_LABEL[post.platform] || post.platform}</Tag>
              {(post.tags || []).map((tag) => (
                <Tag key={tag} color={POST_TAG_COLORS[tag] || "default"}>{tag}</Tag>
              ))}
              {post.hot_rank ? <Tag color="volcano">热榜 #{post.hot_rank}</Tag> : null}
              {post.heat ? <Text type="secondary">热度 {Number(post.heat).toLocaleString()}</Text> : null}
              <Space size={12} className="social-post-stats">
                {post.view_count != null ? <Text type="secondary">阅读 {post.view_count}</Text> : null}
                {post.reply_count != null ? <Text type="secondary">回复 {post.reply_count}</Text> : null}
                {post.useful_count != null ? <Text type="secondary">点赞 {post.useful_count}</Text> : null}
              </Space>
            </div>
            <div className="social-post-title">
              <a href={post.url} target="_blank" rel="noreferrer">
                {title || (body ? `${body.slice(0, 40)}…` : "(无标题)")}
              </a>
            </div>
            {post.stocks?.length ? (
              <div className="social-post-stocks">
                <Text type="secondary">涉及：</Text>
                <Space size={[10, 4]} wrap>
                  {post.stocks.map((stock) => (
                    <StockLink key={stock.symbol} symbol={stock.symbol} name={stock.name} />
                  ))}
                </Space>
              </div>
            ) : null}
            {displayBody && displayBody !== title ? (
              <Paragraph className="social-post-body">{displayBody}</Paragraph>
            ) : null}
            <PostImages images={post.images} />
            <Button type="link" size="small" style={{ paddingLeft: 0 }} onClick={() => toggle(post)}>
              {open ? "收起评论" : post.reply_count ? `查看评论（${post.reply_count}）` : "查看评论"}
            </Button>
            {open ? <PostComments post={post} state={comments[key]} /> : null}
          </div>
        );
      })}
      {posts.length > pageSize ? (
        <Pagination
          size="small"
          align="center"
          style={{ marginTop: 12 }}
          current={currentPage}
          pageSize={pageSize}
          total={posts.length}
          showSizeChanger={false}
          onChange={setPage}
        />
      ) : null}
    </div>
  );
}
