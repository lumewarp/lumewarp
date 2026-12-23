<script setup lang="ts">
// Renders a benchmark chart from `docs/public/charts/<name>-{light,dark}.svg`,
// following the site's colour scheme.
import { computed } from "vue";
import { useData, withBase } from "vitepress";

const props = defineProps<{
  name: string;
  alt: string;
  caption?: string;
}>();

const { isDark } = useData();

const src = computed(() =>
  withBase(`/charts/${props.name}-${isDark.value ? "dark" : "light"}.svg`),
);
</script>

<template>
  <figure class="lw-bench-chart">
    <img
      :src="src"
      :alt="alt"
      width="688"
      loading="lazy"
      style="max-width: 100%; height: auto"
    />
    <figcaption v-if="caption">{{ caption }}</figcaption>
  </figure>
</template>

<style scoped>
.lw-bench-chart {
  margin: 24px 0;
  text-align: center;
}

.lw-bench-chart img {
  display: block;
  margin: 0 auto;
}

.lw-bench-chart figcaption {
  margin-top: 8px;
  font-size: 13px;
  line-height: 1.5;
  color: var(--vp-c-text-2);
}
</style>
