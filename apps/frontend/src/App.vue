<script setup lang="ts">
import { computed } from "vue";
import { RouterView, useRoute } from "vue-router";

import AppShell from "@/components/AppShell.vue";
import ToastHost from "@/components/ToastHost.vue";

const route = useRoute();
const useShell = computed(() => route.name !== "login");
</script>

<template>
  <AppShell v-if="useShell">
    <RouterView />
  </AppShell>
  <RouterView v-else />
  <ToastHost />
</template>
