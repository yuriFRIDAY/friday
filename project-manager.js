(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const overlay = $("projectManagerOverlay");
  if (!overlay) return;

  let projects = [];
  let activeProjectId = null;
  let activeProject = null;
  let includeArchived = false;

  function setFeedback(message, isError) {
    const el = $("pmFeedback");
    el.textContent = message || "";
    el.classList.toggle("error", Boolean(isError));
  }

  async function api(path, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    const response = await fetch(path, opts);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || data.detail || ("Falha HTTP " + response.status));
    return data;
  }

  function node(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function empty(target, message) {
    target.replaceChildren(node("div", "pm-empty", message));
  }

  function renderProjects() {
    const list = $("pmProjectList");
    list.replaceChildren();
    if (!projects.length) {
      empty(list, "Nenhum projeto encontrado.");
      return;
    }
    projects.forEach((project) => {
      const button = node("button", "pm-project-item");
      button.type = "button";
      button.classList.toggle("active", project.id === activeProjectId);
      button.append(
        node("strong", "", project.name),
        node("span", "", String(project.status || "active").toUpperCase())
      );
      button.addEventListener("click", () => loadProject(project.id));
      list.appendChild(button);
    });
  }

  function renderMetrics(summary) {
    const metrics = $("pmMetrics");
    metrics.replaceChildren();
    const items = [
      ["Projetos ativos", summary.active_projects],
      ["Tarefas abertas", summary.open_tasks],
      ["Concluídas", summary.completed_tasks],
      ["Atrasadas", summary.overdue_tasks],
      ["Bloqueadas", summary.blocked_tasks]
    ];
    items.forEach(([label, value]) => {
      const card = node("div", "pm-metric");
      card.append(node("strong", "", value || 0), node("span", "", label));
      metrics.appendChild(card);
    });
  }

  function renderInsights(data) {
    renderMetrics(data.summary || {});
    const list = $("pmRecommendations");
    list.replaceChildren();
    const recommendations = data.priority_recommendations || [];
    if (!recommendations.length) {
      empty(list, "Sem recomendações prioritárias no momento.");
      return;
    }
    recommendations.slice(0, 6).forEach((item) => {
      const card = node("div", "pm-insight-item");
      card.append(
        node("strong", "", (item.project_name || "Projeto") + " · " + (item.title || "Tarefa")),
        node("span", "", (item.reasons || []).join(" · ") + " — " + (item.suggested_action || "Revisar tarefa"))
      );
      list.appendChild(card);
    });
  }

  function renderTasks(tasks) {
    const list = $("pmTaskList");
    list.replaceChildren();
    if (!tasks.length) {
      empty(list, "Este projeto ainda não possui tarefas.");
      return;
    }
    const statuses = [
      ["todo", "A fazer"],
      ["in_progress", "Em andamento"],
      ["blocked", "Bloqueada"],
      ["done", "Concluída"],
      ["cancelled", "Cancelada"]
    ];
    tasks.forEach((task) => {
      const card = node("article", "pm-task-card");
      const top = node("div", "pm-task-top");
      top.append(
        node("strong", "", task.title),
        node("span", "pm-task-priority", String(task.priority || "medium").toUpperCase())
      );
      card.appendChild(top);
      if (task.description) card.appendChild(node("p", "pm-task-description", task.description));
      const meta = node("div", "pm-task-meta");
      const due = task.due_date ? ("Prazo: " + task.due_date) : "Sem prazo";
      const deps = (task.dependencies || []).length;
      meta.append(node("span", "", due + " · " + deps + " dependência(s)"));
      const select = document.createElement("select");
      select.className = "pm-task-status";
      select.setAttribute("aria-label", "Status da tarefa " + task.title);
      statuses.forEach(([value, label]) => {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = label;
        select.appendChild(option);
      });
      select.value = task.status || "todo";
      select.addEventListener("change", async () => {
        const nextStatus = select.value;
        select.disabled = true;
        try {
          await api("/api/tasks/" + task.id, { method: "PATCH", body: { status: nextStatus } });
          setFeedback("Tarefa atualizada.");
          await loadProject(activeProjectId);
        } catch (error) {
          select.value = task.status || "todo";
          setFeedback(error.message, true);
          select.disabled = false;
        }
      });
      meta.appendChild(select);
      card.appendChild(meta);
      list.appendChild(card);
    });
  }

  async function loadProject(projectId) {
    activeProjectId = projectId;
    activeProject = projects.find((item) => item.id === projectId) || null;
    renderProjects();
    if (!activeProject) return;
    $("pmOverview").replaceChildren(
      node("h2", "", activeProject.name),
      node("p", "", (activeProject.description || "Sem descrição") + " · " + String(activeProject.status).toUpperCase())
    );
    $("pmTaskHeading").textContent = "Tarefas · " + activeProject.name;
    const archived = activeProject.status === "archived";
    $("pmArchiveProjectBtn").disabled = false;
    $("pmArchiveProjectBtn").textContent = archived ? "RESTAURAR PROJETO" : "ARQUIVAR PROJETO";
    $("pmTaskForm").classList.toggle("hidden", archived);
    try {
      const data = await api("/api/projects/" + projectId + "/tasks");
      renderTasks(data.tasks || []);
      const insights = await api("/api/project-intelligence");
      renderInsights(insights);
      setFeedback("Projeto sincronizado.");
    } catch (error) {
      setFeedback(error.message, true);
      empty($("pmTaskList"), "Não foi possível carregar as tarefas.");
    }
  }

  async function loadProjects(preferredId) {
    setFeedback("Sincronizando projetos...");
    try {
      const data = await api("/api/projects?include_archived=" + (includeArchived ? "true" : "false"));
      projects = data.projects || [];
      if (preferredId && projects.some((p) => p.id === preferredId)) activeProjectId = preferredId;
      else if (!projects.some((p) => p.id === activeProjectId)) activeProjectId = projects.length ? projects[0].id : null;
      renderProjects();
      if (activeProjectId !== null) await loadProject(activeProjectId);
      else {
        activeProject = null;
        $("pmOverview").replaceChildren(node("h2", "", "Selecione um projeto"), node("p", "", "Crie ou selecione um projeto para começar."));
        $("pmTaskHeading").textContent = "Tarefas";
        $("pmArchiveProjectBtn").disabled = true;
        $("pmTaskForm").classList.add("hidden");
        empty($("pmTaskList"), "Nenhum projeto selecionado.");
        const insights = await api("/api/project-intelligence");
        renderInsights(insights);
        setFeedback("Projetos carregados.");
      }
    } catch (error) {
      setFeedback(error.message, true);
    }
  }

  async function openProjectManager() {
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    await loadProjects(activeProjectId);
  }

  function closeProjectManager() {
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }

  $("openProjectManagerBtn").addEventListener("click", openProjectManager);
  $("closeProjectManagerBtn").addEventListener("click", closeProjectManager);
  $("pmRefreshBtn").addEventListener("click", () => loadProjects(activeProjectId));
  $("pmShowArchived").addEventListener("change", (event) => {
    includeArchived = event.target.checked;
    loadProjects(activeProjectId);
  });

  $("pmProjectForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("pmProjectName").value.trim();
    if (!name) return;
    const button = event.submitter;
    if (button) button.disabled = true;
    try {
      const result = await api("/api/projects", {
        method: "POST",
        body: { name, description: $("pmProjectDescription").value.trim() }
      });
      $("pmProjectForm").reset();
      await loadProjects(result.project.id);
      setFeedback("Projeto criado com sucesso.");
    } catch (error) {
      setFeedback(error.message, true);
    } finally {
      if (button) button.disabled = false;
    }
  });

  $("pmTaskForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!activeProjectId || !activeProject || activeProject.status === "archived") return;
    const title = $("pmTaskTitle").value.trim();
    if (!title) return;
    const button = event.submitter;
    if (button) button.disabled = true;
    try {
      await api("/api/projects/" + activeProjectId + "/tasks", {
        method: "POST",
        body: {
          title,
          description: $("pmTaskDescription").value.trim(),
          priority: $("pmTaskPriority").value,
          due_date: $("pmTaskDueDate").value || null
        }
      });
      $("pmTaskForm").reset();
      await loadProject(activeProjectId);
      setFeedback("Tarefa adicionada.");
    } catch (error) {
      setFeedback(error.message, true);
    } finally {
      if (button) button.disabled = false;
    }
  });

  $("pmArchiveProjectBtn").addEventListener("click", async () => {
    if (!activeProject) return;
    const nextStatus = activeProject.status === "archived" ? "active" : "archived";
    $("pmArchiveProjectBtn").disabled = true;
    try {
      await api("/api/projects/" + activeProject.id, {
        method: "PATCH",
        body: { status: nextStatus }
      });
      await loadProjects(activeProject.id);
      setFeedback(nextStatus === "archived" ? "Projeto arquivado; os dados foram preservados." : "Projeto restaurado.");
    } catch (error) {
      setFeedback(error.message, true);
    } finally {
      $("pmArchiveProjectBtn").disabled = false;
    }
  });

  window.openProjectManager = openProjectManager;
  window.closeProjectManager = closeProjectManager;
})();