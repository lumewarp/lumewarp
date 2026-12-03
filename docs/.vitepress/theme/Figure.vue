<script setup lang="ts">
// Inlines a hand-drawn SVG from `docs/public/figures/<name>.svg` so it inherits
// VitePress CSS variables, follows dark mode, and keeps text selectable.
// See the figure kit authoring note at the top of `custom.css` for canvas size,
// grid, classes, and marker ids (`fig-arrow`, `fig-arrow-warn`).
import { computed, onMounted } from "vue";

const SHARED_DEFS_ID = "lw-fig-shared-defs";

const SHARED_DEFS_SVG = `
<svg id="${SHARED_DEFS_ID}" class="lw-fig-shared-defs" aria-hidden="true" focusable="false" width="0" height="0">
  <defs>
    <marker id="fig-arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto-start-reverse">
      <path d="M 1 1.5 L 9 5 L 1 8.5 z" class="fig-marker" />
    </marker>
    <marker id="fig-arrow-warn" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto-start-reverse">
      <path d="M 1 1.5 L 9 5 L 1 8.5 z" class="fig-marker-warn" />
    </marker>
  </defs>
</svg>`.trim();

// @ts-expect-error virtual module provided by `figuresPlugin` in `.vitepress/config.ts`
import figures from "virtual:lumewarp-figures";

const props = defineProps<{
  name: string;
  caption?: string;
  alt?: string;
}>();

const svgContent = computed(() => {
  return (figures as Record<string, string>)[props.name] ?? null;
});

onMounted(() => {
  if (typeof document === "undefined") return;
  if (document.getElementById(SHARED_DEFS_ID)) return;
  const tpl = document.createElement("template");
  tpl.innerHTML = SHARED_DEFS_SVG;
  const el = tpl.content.firstElementChild;
  if (el) document.body.appendChild(el);
});
</script>

<template>
  <figure class="lw-figure vp-raw">
    <div
      v-if="svgContent"
      class="lw-figure-frame"
      :aria-label="alt || caption || name"
      v-html="svgContent"
    />
    <div v-else class="lw-figure-missing">
      figure {{ name }} pending
    </div>
    <figcaption v-if="caption" class="lw-figure-caption">
      {{ caption }}
    </figcaption>
  </figure>
</template>
