import { createPinia } from "pinia";
import { createApp } from "vue";

import App from "@/App.vue";
import { getPublicRuntimeConfig } from "@/config/runtime";
import { createAppRouter } from "@/router";
import { useAuthStore } from "@/stores/auth";
import { useToastStore } from "@/stores/toast";
import "@/styles/workbench.css";

const app = createApp(App);
const pinia = createPinia();
const router = createAppRouter(false);

app.use(pinia);
app.use(router);

document.title = getPublicRuntimeConfig().title;

const auth = useAuthStore(pinia);
const toast = useToastStore(pinia);
auth.bindApiClient(() => {
  toast.push("登录会话已失效，请重新登录。", "warning");
  if (router.currentRoute.value.name !== "login") {
    void router.replace({ name: "login" });
  }
});

app.mount("#app");
