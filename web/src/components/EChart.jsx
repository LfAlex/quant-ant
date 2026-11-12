import { useEffect, useRef } from "react";
import * as echarts from "echarts";

export default function EChart({ option, height = 320, notMerge = true }) {
  const containerRef = useRef(null);
  const chartRef = useRef(null);

  useEffect(() => {
    if (!containerRef.current) {
      return undefined;
    }
    const chart = echarts.init(containerRef.current, null, { renderer: "canvas" });
    chartRef.current = chart;
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(containerRef.current);
    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !option) {
      return;
    }
    chart.setOption(option, notMerge);
  }, [option, notMerge]);

  return <div ref={containerRef} style={{ width: "100%", height }} />;
}
