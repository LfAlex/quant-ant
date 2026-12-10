const FOCUS_SELECTOR = ".stock-focus, .training-focus";

// 专注模式可能是原生全屏：弹层挂 body 会落在全屏子树外而不可见，
// 触发元素在专注容器内时把弹层挂进容器。
export function focusPopupContainer(node) {
  return node?.closest?.(FOCUS_SELECTOR) || document.body;
}

export function focusModalContainer() {
  if (typeof document === "undefined") return undefined;
  return document.querySelector(FOCUS_SELECTOR) || document.body;
}
