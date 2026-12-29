<script setup lang="ts">
import { useToastStore } from "@/stores/toast";

const toast = useToastStore();
</script>

<template>
  <div class="wb-toast-host" aria-live="polite" aria-atomic="true">
    <div v-for="item in toast.items" :key="item.id" class="wb-toast" :class="item.kind">
      <span>{{ item.message }}</span>
      <button type="button" class="wb-btn sm" @click="toast.dismiss(item.id)">关闭</button>
    </div>
  </div>
</template>
