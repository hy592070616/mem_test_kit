// Web Workbench native ES Module entrypoint: hydrates session defaults, mounts theme toggle, and starts hash router.
import {
  cacheData, explorerCatalog, opsData, profileData, reportCatalog, taskData, warmMenus,
} from "./components/page-data.js";
import { applyInstanceBadge, getDefaults } from "./core/api.js";
import { hydrateDefaultsFromSession } from "./core/cache.js";
import { initThemeToggle, preloadModules } from "./core/dom.js";
import { createRouter } from "./core/router.js";
import { state } from "./core/state.js";

// Lazy page modules: warm the browser module cache on idle so the first navigation skips the network.
const PREFETCH_MODULES = [
  "./pages/tasks-list.js",
  "./components/profile-editor.js",
  "./pages/tasks-detail.js",
  "./pages/suite-detail.js",
  "./pages/tasks-create.js",
  "./pages/tasks-routine-launch.js",
  "./pages/inspector-page.js",
  "./pages/daily-overview.js",
  "./pages/profiles-workbench.js",
  "./pages/environments-page.js",
  "./pages/bench.js",
];

// modulepreload need not recurse into a page's imports. Also start these on
// direct links and quick clicks that arrive before the first idle callback.
const MENU_DEPENDENCIES = {
  configs: ["./pages/profiles-models.js", "./pages/profiles-systems.js"],
  environments: ["./pages/ops-page.js"],
  daily: ["./components/trend-frame.js"],
  storage: [
    "./pages/inspector-diag.js", "./pages/inspector-helpers.js", "./pages/inspector-questions.js",
    "./pages/inspector-rail.js", "./pages/inspector-records.js", "./pages/inspector-render.js",
    "./pages/inspector-shell.js",
  ],
};

// The request may reject before import() resolves, including on a quick route change.
// The view still receives the original promise and handles the error as usual.
function alongsideImport(request) {
  request?.catch(() => {});
  return request;
}

async function bootstrap() {
  state.main = document.querySelector("main");
  const hydrated = hydrateDefaultsFromSession();
  if (hydrated) {
    state.settings = hydrated;
    applyInstanceBadge(hydrated);
  }
  initThemeToggle();

  const handlers = {
    tasks: async ({ gen, query, defaultsP, opts }) => {
      const pending = !opts.prefetched && alongsideImport(taskData(defaultsP));
      const { listPage } = await import("./pages/tasks-list.js");
      if (gen === state.generation) return listPage(gen, query, defaultsP, { ...opts, pending });
    },
    launch: async ({ gen, query, defaultsP }) => {
      const params = new URLSearchParams(query);
      const plan = params.get("plan");
      if (plan) {
        const { showRoutineLaunch } = await import("./pages/tasks-routine-launch.js");
        return showRoutineLaunch(gen, plan, defaultsP);
      }
      const { launchPage } = await import("./pages/tasks-create.js");
      return launchPage(gen, params, defaultsP);
    },
    suite: async ({ gen, id, defaultsP, opts }) => {
      if (!id) return handlers.tasks({ gen, query: "", defaultsP, opts });
      const { suiteDetailPage } = await import("./pages/suite-detail.js");
      return suiteDetailPage(decodeURIComponent(id), gen, defaultsP, opts);
    },
    task: async ({ gen, id, defaultsP, opts }) => {
      if (!id) return handlers.tasks({ gen, query: "", defaultsP, opts });
      const { taskDetailPage } = await import("./pages/tasks-detail.js");
      return taskDetailPage(id, gen, defaultsP, opts);
    },
    configs: ctx => handlers.profiles(ctx),
    profiles: async ({ gen, query, defaultsP, opts }) => {
      preloadModules(MENU_DEPENDENCIES.configs, import.meta.url);
      const pending = !opts.prefetched && alongsideImport(profileData(defaultsP));
      const { profilesPage } = await import("./pages/profiles-workbench.js");
      if (gen === state.generation) return profilesPage(gen, query, defaultsP, { ...opts, pending });
    },
    "profile-new": async ({ gen, id, query, defaultsP }) => {
      const { profileEditorPage } = await import("./components/profile-editor.js");
      return profileEditorPage(gen, "profile-new", id, new URLSearchParams(query || ""), defaultsP);
    },
    "profile-edit": async ({ gen, id, query, defaultsP }) => {
      const { profileEditorPage } = await import("./components/profile-editor.js");
      return profileEditorPage(gen, "profile-edit", id, new URLSearchParams(query || ""), defaultsP);
    },
    "profile-copy": async ({ gen, id, query, defaultsP }) => {
      const { profileEditorPage } = await import("./components/profile-editor.js");
      return profileEditorPage(gen, "profile-copy", id, new URLSearchParams(query || ""), defaultsP);
    },
    "profile-diff": async ({ gen, query }) => {
      const { profileDiffPage } = await import("./components/profile-editor.js");
      return profileDiffPage(gen, new URLSearchParams(query || ""));
    },
    environments: async ({ gen, defaultsP }) => {
      preloadModules(MENU_DEPENDENCIES.environments, import.meta.url);
      const pending = { cache: cacheData(), ops: opsData() };
      const { environmentPage } = await import("./pages/environments-page.js");
      if (gen === state.generation) return environmentPage(gen, defaultsP, pending);
    },
    storage: async ({ gen, query }) => {
      preloadModules(MENU_DEPENDENCIES.storage, import.meta.url);
      const pending = alongsideImport(explorerCatalog());
      const { storagePage } = await import("./pages/inspector-page.js");
      if (gen === state.generation) return storagePage(gen, query, pending);
    },
    daily: async ({ gen, query, opts }) => {
      preloadModules(MENU_DEPENDENCIES.daily, import.meta.url);
      const period = new URLSearchParams(query).get("period") === "weekly" ? "weekly" : "daily";
      const pending = !opts.prefetched && alongsideImport(reportCatalog(period));
      const { dailyPage } = await import("./pages/daily-overview.js");
      if (gen === state.generation) return dailyPage(gen, query, { ...opts, pending });
    },
    bench: async ({ gen, query, defaultsP, opts }) => {
      const { benchPage } = await import("./pages/bench.js");
      if (gen === state.generation) return benchPage(gen, query, defaultsP, opts);
    },
  };

  const router = createRouter({ handlers, getDefaults });
  await router.start();
  const onIdle = window.requestIdleCallback || ((cb) => setTimeout(cb, 1500));
  if (!navigator.connection?.saveData) onIdle(() => {
    preloadModules([...PREFETCH_MODULES, ...Object.values(MENU_DEPENDENCIES).flat()], import.meta.url, "low");
    if (state.generation === 1 && state.renderedRouteKey === "tasks/") warmMenus();
  });
}

bootstrap();
