import { createContext, useContext } from "react";

// 全站个股下钻抽屉：Provider 在 App 层挂载一次，列表里的个股名称统一调用 openStockDrawer。
// 故意保持轻量（只依赖 react），页面/组件引用它不会把重量级图表组件拉进测试环境。
// 无 Provider 时返回 null，StockLink 会降级为普通 Link 跳个股详情页。
export const StockDrawerContext = createContext(null);

export function useStockDrawer() {
  return useContext(StockDrawerContext);
}
