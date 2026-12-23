import DefaultTheme from "vitepress/theme";
import type { Theme } from "vitepress";
import BenchChart from "./BenchChart.vue";
import Figure from "./Figure.vue";
import SwaggerUi from "./SwaggerUi.vue";
import "./custom.css";

export default {
  extends: DefaultTheme,
  enhanceApp({ app }) {
    app.component("BenchChart", BenchChart);
    app.component("Figure", Figure);
    app.component("SwaggerUi", SwaggerUi);
  },
} satisfies Theme;
