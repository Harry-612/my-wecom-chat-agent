/* 团队协作前端：深色侧栏 + 统计卡片 + 卡片式待办，手机自动变顶部横条 */
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var state = {
    user: null, page: "workflow", counts: {}, pendingCount: 0, suggestCount: 0, workflowBatch: "",
    todos: [], filter: "all"
  };

  /* ---------- 基础工具 ---------- */

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function api(url, opts) {
    return fetch(url, Object.assign({ credentials: "same-origin" }, opts || {}))
      .then(function (r) { return r.json().then(function (j) { return { status: r.status, body: j }; }); });
  }

  function post(url, data) {
    return api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data || {}) });
  }

  function toast(text, bad) {
    var n = document.createElement("div");
    n.textContent = text;
    n.style.cssText = "position:fixed;left:50%;top:20px;transform:translateX(-50%);background:" +
      (bad ? "#dc2626" : "#101828") + ";color:#fff;padding:11px 18px;border-radius:10px;" +
      "font-size:13.5px;z-index:999;box-shadow:0 8px 24px rgba(0,0,0,.25);max-width:80vw;text-align:center";
    document.body.appendChild(n);
    setTimeout(function () { n.remove(); }, 2600);
  }

  // 按待办标题判断类型，给个图标让人一眼认出是什么活
  function iconOf(title) {
    var t = title || "";
    if (/库存|补货/.test(t)) return "📦";
    if (/收款/.test(t)) return "💰";
    if (/尺寸|重量/.test(t)) return "📐";
    if (/国家|平台/.test(t)) return "🌍";
    if (/供应商中文全称|合作|发货/.test(t)) return "🏭";
    if (/金山在线六表|填写金山/.test(t)) return "📝";
    if (/Ota|OTA|奥塔|金山/.test(t)) return "📊";
    if (/图片|说明书|认证/.test(t)) return "🖼";
    return "📌";
  }

  /* ---------- 导航 ---------- */

  function navItems() {
    var isAdmin = state.user.role === "admin";
    var items = [
      { key: "workflow", label: "批次工作流", ico: "🧭" },
      { key: "zero-stock", label: "补货确认", ico: "📦" },
      { key: "groups", label: "供应商群", ico: "👥", hideFor: "operations" },
      { key: "messages", label: "消息记录", ico: "💬" },
      { key: "changes", label: "改动记录", ico: "📝" },
      { key: "suggestions", label: "规则建议", ico: "💡" },
      { key: "archived", label: "已处理批次", ico: "📦" }
    ];
    if (isAdmin) {
      items.push(
        { key: "alltodos", label: "全员待办", ico: "📋" },
        { key: "pending", label: "注册审批", ico: "⏳" },
        { key: "users", label: "人员管理", ico: "👤" },
        { key: "allfeedback", label: "全部反馈", ico: "💬" }
      );
    }
    return items;
  }

  function renderNav() {
    var items = navItems().filter(function (i) {
      return !(i.hideFor && i.hideFor === state.user.role);
    });
    var main = items.slice(1);
    $("nav").innerHTML =
      '<div class="nav-group">' +
      items.slice(0, 1).map(navHtml).join("") +
      '<div class="nav-title">功能</div>' +
      main.map(navHtml).join("") +
      "</div>";

    $("nav").querySelectorAll("[data-page]").forEach(function (b) {
      b.addEventListener("click", function () {
        state.currentRoomid = ""; state.page = b.dataset.page;
        state.filter = "all";
        render();
      });
    });
  }

  function navHtml(it) {
    var c = it.count ? '<span class="count">' + (it.count > 99 ? "99+" : it.count) + "</span>" : "";
    return '<button class="nav-item ' + (state.page === it.key ? "active" : "") + '" data-page="' + it.key + '">' +
      '<span class="ico">' + it.ico + "</span><span>" + esc(it.label) + "</span>" + c + "</button>";
  }

  function renderWho() {
    var u = state.user;
    var same = u.display_name === u.role_label;
    $("who").innerHTML = "<b>" + esc(u.display_name) + "</b>" +
      (same ? '<span class="role">已登录</span>' : '<span class="role">' + esc(u.role_label) + "</span>");
  }

  /* ---------- 通用组件 ---------- */

  function pageHead(title, sub) {
    return '<div class="page-head"><h2>' + esc(title) + "</h2>" +
      (sub ? '<div class="sub">' + esc(sub) + "</div>" : "") + "</div>";
  }

  function statCards(list) {
    return '<div class="stat-row">' + list.map(function (s) {
      return '<div class="stat"><div class="n">' + esc(s.n) + '</div><div class="l">' + esc(s.l) +
        "</div>" + (s.t ? '<div class="t">' + esc(s.t) + "</div>" : "") + "</div>";
    }).join("") + "</div>";
  }

  function emptyBox(icon, text) {
    return '<div class="empty"><div class="big">' + icon + "</div>" + esc(text) + "</div>";
  }

  /* ---------- 待办渲染 ---------- */

  function templateBody(todo) {
    if (!todo) return "";
    var note = String(todo.note || "").trim();
    if (note && note !== "人工已线下完成") return note;
    return String(todo.detail || todo.title || "").trim();
  }

  function renderTodos(items, showRole) {
    if (!items.length) {
      return emptyBox("🎉", "当前没有待办。有新资料进来会自动出现在这里。");
    }
    return items.map(function (t) {
      var tags = "";
      if (showRole) tags += '<span class="tag role-' + esc(t.role) + '">' + esc(t.role_label) + "</span>";
      if (t.batch_id) tags += '<span class="tag">' + esc(t.batch_id) + "</span>";
      if (t.sku) tags += '<span class="tag">' + esc(t.sku) + "</span>";
      // 未建群：批次还在内部群阶段，没有对应的供应商群可追问
      if (!t.roomid && t.supplier_question) tags += '<span class="tag warn" title="该批次还没有对应的供应商群，暂时无法在群里追问">未建群</span>';
      if (t.status !== "open") tags += '<span class="tag ' + (t.status === "done" ? "ok" : "warn") + '">' +
        (t.status === "done" ? "已处理" : "有问题") + "</span>";

      var copyBtn = "";
      if (t.status === "open" && t.supplier_question && t.batch_id) {
        copyBtn = '<button class="btn small" data-check-fields="' + esc(t.batch_id) + '">核对本批追问</button>';
      } else if (t.status === "open") {
        copyBtn = '<button class="btn small edit-template" data-edit-note="' + t.id + '">修改模板</button>' +
          (templateBody(t) ? '<button class="btn small copy-template" data-copy-note="' + t.id + '">复制模板</button>' : '');
      }
      var isOperationsDecision = state.user && state.user.role === "operations" &&
        t.status === "open" && /库存\/补货待运营确认|库存与补货都/.test(String(t.title || ""));
      var isArchiveReview = state.user && state.user.role === "operations" &&
        t.status === "open" && /网盘资料待运营检查/.test(String(t.title || ""));
      var actions = t.status === "open"
        ? (isArchiveReview
          ? '<div class="t-actions"><button class="btn ok small" data-archive-review="approved" data-archive-id="' + t.id + '">✓ 检查通过</button>' +
            '<button class="btn danger small" data-archive-review="needs_fix" data-archive-id="' + t.id + '">需要整改</button></div>'
          : isOperationsDecision
          ? '<div class="t-actions"><button class="btn primary small" data-op-decision="continue" data-op-id="' + t.id + '">确认继续整理</button>' +
            '<button class="btn small" data-op-decision="skip" data-op-id="' + t.id + '">不整理</button>' + copyBtn + '</div>'
          : '<div class="t-actions">' +
            '<button class="btn primary small" data-execute="' + t.id + '">立即办理</button>' +
            copyBtn + '</div>')
        : "";
      if (t.status === "open" && String(t.source || "").indexOf("zero_stock:") === 0) {
        actions = '<div class="t-actions"><button class="btn primary small" data-open-stock="' +
          esc(t.batch_id) + '">查看补货确认</button></div>';
      }

      return '<article class="todo role-' + esc(t.role) + (t.status !== "open" ? " done" : "") + '">' +
        '<div class="t-head"><div class="t-icon">' + iconOf(t.title) + "</div>" +
        '<div class="t-title">' + esc(t.title) + "</div></div>" +
        '<div class="t-detail" data-template-body="' + esc(t.id) + '">' + esc(t.status === "open" ? templateBody(t) : t.detail) + "</div>" +
        (t.detail && t.status === "open" && t.detail !== templateBody(t) ? '<details class="todo-context"><summary>查看原始事项</summary><div>' + esc(t.detail) + '</div></details>' : "") +
        '<div class="t-meta">' + tags + "</div>" + actions + "</article>";
    }).join("");
  }


  /* 自定义弹窗：替代 prompt，点「取消」返回 null，不提交任何东西 */
  function askNote(message, placeholder, allowEmpty) {
    return new Promise(function (resolve) {
      var overlay = document.createElement("div");
      overlay.style.cssText = "position:fixed;inset:0;background:rgba(16,24,40,.45);z-index:1000;" +
        "display:flex;align-items:center;justify-content:center;padding:20px";
      overlay.innerHTML =
        '<div style="background:#fff;border-radius:16px;padding:22px 24px;width:100%;max-width:420px;box-shadow:0 20px 60px rgba(0,0,0,.3)">' +
        '<div style="font-size:15px;font-weight:600;margin-bottom:6px">' + esc(message) + '</div>' +
        '<input id="ask-note-input" placeholder="' + esc(placeholder) + '" style="width:100%;margin:10px 0 16px;padding:11px 13px;border:1px solid #e6eaf2;border-radius:10px;font-size:14px;font-family:inherit">' +
        '<div style="display:flex;justify-content:flex-end;gap:10px">' +
        '<button id="ask-cancel" class="btn">取消</button>' +
        '<button id="ask-ok" class="btn primary" ' + (allowEmpty ? '' : 'disabled') + '>确定</button></div></div>';
      document.body.appendChild(overlay);

      var input = overlay.querySelector("#ask-note-input");
      var ok = overlay.querySelector("#ask-ok");
      var done = function (v) { overlay.remove(); resolve(v); };

      if (!allowEmpty) {
        input.addEventListener("input", function () {
          ok.disabled = !input.value.trim();
        });
      }
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter" && !ok.disabled) done(input.value.trim());
        if (e.key === "Escape") done(null);
      });
      overlay.querySelector("#ask-cancel").addEventListener("click", function () { done(null); });
      ok.addEventListener("click", function () { done(input.value.trim()); });
      overlay.addEventListener("click", function (e) { if (e.target === overlay) done(null); });
      input.focus();
    });
  }

  function templateTargetType(todo) {
    return todo && todo.role === "developer" ? "developer_private" : "supplier_group";
  }

  function recordTemplateCopy(todoIds, batchId, roomid, targetType, content) {
    if (!content || !String(content).trim() || !batchId) return Promise.resolve({ body: { ok: true } });
    return post("/api/template/copy", {
      todo_ids: todoIds || [],
      batch_id: batchId,
      roomid: roomid || "",
      target_type: targetType || "supplier_group",
      content: String(content).trim()
    }).then(function (r) {
      if (!r.body || !r.body.ok) toast((r.body && r.body.error) || "复制记录失败", true);
      return r;
    }).catch(function () {
      toast("复制记录失败，请稍后重试", true);
      return { body: { ok: false } };
    });
  }

  function showTemplateEditor(title, content, onSave) {
    var overlay = document.createElement("div");
    overlay.style.cssText = "position:fixed;inset:0;background:rgba(15,23,42,.48);display:flex;align-items:center;justify-content:center;z-index:1200;padding:20px";
    overlay.innerHTML =
      '<div style="background:#fff;border-radius:14px;width:100%;max-width:700px;max-height:88vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 20px 60px rgba(0,0,0,.3)">' +
      '<div style="padding:16px 20px;border-bottom:1px solid #eef0f4;font-weight:600">' + esc(title || "修改模板") + '</div>' +
      '<div style="padding:16px 20px;flex:1;overflow:auto"><textarea id="template-editor-text" style="width:100%;min-height:300px;padding:11px 13px;border:1px solid #d0d5dd;border-radius:9px;resize:vertical;font-family:inherit;font-size:13px;line-height:1.75">' + esc(content || "") + '</textarea>' +
      '<div class="muted" style="font-size:12px;margin-top:7px">改完点「确认」保存；确认之后「复制全部追问」复制的就是你改过的版本。</div></div>' +
      '<div style="padding:12px 20px;border-top:1px solid #eef0f4;display:flex;justify-content:flex-end;gap:8px"><button id="template-editor-cancel" class="btn small">← 取消</button><button id="template-editor-save" class="btn primary small">✓ 确认</button></div></div>';
    document.body.appendChild(overlay);
    var close = function () { overlay.remove(); };
    overlay.querySelector("#template-editor-cancel").addEventListener("click", close);
    overlay.addEventListener("click", function (e) { if (e.target === overlay) close(); });
    overlay.querySelector("#template-editor-save").addEventListener("click", function () {
      var value = (overlay.querySelector("#template-editor-text").value || "").trim();
      if (!value) { toast("模板内容不能为空", true); return; }
      onSave(value, close);
    });
    overlay.querySelector("#template-editor-text").focus();
  }

  function showTodoTemplateEditor(todo, after) {
    if (!todo) return;
    showTemplateEditor("修改模板 · " + (todo.title || ""), templateBody(todo), function (content, close) {
      post("/api/template/draft", {
        todo_id: todo.id,
        batch_id: todo.batch_id || "",
        roomid: todo.roomid || "",
        target_type: templateTargetType(todo),
        content: content
      }).then(function (r) {
        if (!r.body || !r.body.ok) { toast((r.body && r.body.error) || "模板保存失败", true); return; }
        todo.note = r.body.draft && r.body.draft.content || content;
        todo.template_custom = true;
        close();
        toast("模板已保存");
        if (after) after();
      }).catch(function () { toast("模板保存失败", true); });
    });
  }

  function reviewArchiveTodo(todo, decision, button, refresh) {
    if (!todo) return;
    var submit = function (note) {
      if (button) button.disabled = true;
      post("/api/operations/archive_review", {
        todo_id: todo.id,
        batch_id: todo.batch_id || "",
        decision: decision,
        note: note || ""
      }).then(function (r) {
        if (r.body && r.body.ok) {
          toast(decision === "approved" ? "已记录网盘资料检查通过" : "已退回整改，待重新上传");
          if (refresh) refresh(); else load();
        } else {
          if (button) button.disabled = false;
          toast((r.body && r.body.error) || "保存运营复核结果失败", true);
        }
      }).catch(function () {
        if (button) button.disabled = false;
        toast("保存运营复核结果失败", true);
      });
    };
    if (decision === "needs_fix") {
      askNote("填写网盘资料整改原因", "例如：图片未按 SKU 命名、缺少尺寸图", false).then(function (note) {
        if (note !== null) submit(note);
      });
    } else {
      submit("");
    }
  }

  function bindTodoActions(root, items, afterDecision) {
    root = root || document;
    root.querySelectorAll("[data-open-stock]").forEach(function (button) {
      button.addEventListener("click", function () {
        state.stockQuery = button.dataset.openStock;
        state.page = "zero-stock";
        render();
      });
    });
    root.querySelectorAll("[data-check-fields]").forEach(function (button) {
      button.onclick = function () { showEvidencePanel(button.dataset.checkFields, "questions"); };
    });
    items = items || state.todos || [];
    function refresh() {
      if (afterDecision) afterDecision();
      else if (state.currentRoomid) pageGroupDetail(state.currentRoomid);
      else render();
    }
    root.querySelectorAll("[data-edit-note]").forEach(function (b) {
      b.addEventListener("click", function () {
        var id = b.getAttribute("data-edit-note");
        var todo = items.filter(function (t) { return String(t.id) === String(id); })[0];
        showTodoTemplateEditor(todo, function () {
          refresh();
        });
      });
    });
    root.querySelectorAll("[data-copy-note]").forEach(function (b) {
      b.addEventListener("click", function () {
        var id = b.getAttribute("data-copy-note");
        var todo = items.filter(function (t) { return String(t.id) === String(id); })[0];
        var value = templateBody(todo);
        if (!value) return;
        copyReviewedTemplate(value, [Number(id)],
          todo.batch_id, todo.roomid, templateTargetType(todo));
      });
    });
    root.querySelectorAll("[data-archive-review]").forEach(function (b) {
      b.addEventListener("click", function () {
        var id = Number(b.getAttribute("data-archive-id"));
        var todo = items.filter(function (t) { return Number(t.id) === id; })[0];
        reviewArchiveTodo(todo, b.getAttribute("data-archive-review"), b, function () {
          refresh();
        });
      });
    });
    root.querySelectorAll("[data-op-decision]").forEach(function (b) {
      b.addEventListener("click", function () {
        var id = Number(b.getAttribute("data-op-id"));
        var todo = items.filter(function (t) { return Number(t.id) === id; })[0];
        if (!todo) return;
        var decision = b.getAttribute("data-op-decision");
        var siblings = root.querySelectorAll("[data-op-decision]");
        siblings.forEach(function (x) { x.disabled = true; });
        post("/api/operations/decision", {
          todo_id: id,
          batch_id: todo.batch_id || "",
          decision: decision
        }).then(function (r) {
          if (r.body && r.body.ok) {
            toast(decision === "skip" ? "已记录不整理，该批次后续待办已停止" : "已记录继续整理");
            refresh();
          } else {
            siblings.forEach(function (x) { x.disabled = false; });
            toast((r.body && r.body.error) || "保存运营决定失败", true);
          }
        }).catch(function () {
          siblings.forEach(function (x) { x.disabled = false; });
          toast("保存运营决定失败", true);
        });
      });
    });
    root.querySelectorAll("[data-execute]").forEach(function (b) {
      b.addEventListener("click", function () {
        openExecuteDialog(Number(b.dataset.execute));
      });
    });
  }

  /* 剪贴板兜底：无 clipboard API 时用临时 textarea + execCommand */
  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;left:-9999px;top:0";
    (Array.from(document.querySelectorAll("dialog[open]")).pop() || document.body).appendChild(ta);
    ta.select();
    try { return document.execCommand("copy"); } catch (e) { return false; } finally { ta.remove(); }
  }

  /* 「立即办理」弹窗：和智能体多轮对话，收集信息后自行改动 */
  function openExecuteDialog(todoId) {
    var todo = null;
    (state.todos || []).forEach(function (t) { if (t.id === todoId) todo = t; });
    if (!todo) return;

    var history = []; // 本轮对话上下文

    var overlay = document.createElement("div");
    overlay.style.cssText = "position:fixed;inset:0;background:rgba(16,24,40,.5);z-index:1000;" +
      "display:flex;align-items:center;justify-content:center;padding:20px";
    overlay.innerHTML =
      '<div style="background:#fff;border-radius:16px;width:100%;max-width:560px;height:min(640px,90vh);' +
      "display:flex;flex-direction:column;box-shadow:0 24px 70px rgba(0,0,0,.35);overflow:hidden\">" +
      '<div style="padding:16px 20px;border-bottom:1px solid #eef0f4;display:flex;align-items:center;gap:10px">' +
      '<div style="width:34px;height:34px;border-radius:9px;background:#eef4ff;display:flex;align-items:center;justify-content:center;font-size:17px">' +
      iconOf(todo.title) + '</div>' +
      '<div style="flex:1;min-width:0"><div style="font-weight:600;font-size:14.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">' +
      esc(todo.title) + '</div><div class="muted" style="font-size:12px">立即办理 · 智能体协助</div></div>' +
      '<button id="exe-close" style="border:0;background:none;font-size:20px;cursor:pointer;color:#7b8794;padding:4px 8px">×</button></div>' +
      '<div id="exe-body" style="flex:1;overflow-y:auto;padding:16px 20px;display:flex;flex-direction:column;gap:12px;background:#f8fafd"></div>' +
      '<div style="padding:12px 16px;border-top:1px solid #eef0f4;display:flex;gap:10px;align-items:flex-end">' +
      '<label style="cursor:pointer;align-self:flex-end;padding:11px 12px;border:1px solid #e6eaf2;border-radius:10px;font-size:16px" title="上传佐证文件">📎' +
      '<input type="file" id="exe-file" style="display:none" multiple></label>' +
      '<textarea id="exe-input" placeholder="把要补充的信息告诉智能体，例如：供应商中文全称是深圳某某有限公司…" ' +
      'style="flex:1;min-height:44px;max-height:120px;resize:none;padding:11px 13px;border:1px solid #e6eaf2;border-radius:10px;font-family:inherit;font-size:14px"></textarea>' +
      '<button id="exe-send" class="btn primary" style="align-self:flex-end">发送</button></div></div>';
    document.body.appendChild(overlay);

    var body = overlay.querySelector("#exe-body");
    // 供应商模板按当前策略由员工审核后复制到企微手工发送。
    if (todo.roomid) {
      var pushBox = document.createElement("div");
      pushBox.style.cssText = "align-self:stretch;display:flex;gap:8px;align-items:center;flex-wrap:wrap";
      pushBox.innerHTML =
        (todo.role === "developer"
          ? '<button id="exe-to-data" class="btn small" style="background:#fff7ed;color:#c2410c;border:1px solid #fed7aa">↪ 开发给不了，转数据组</button>'
          : "") +
        '<span class="muted" style="font-size:11.5px">模板请在批次流程中修改并复制，再到企微人工发送</span>' +
        '<span id="push-msg" style="font-size:12px"></span>';
      body.appendChild(pushBox);
      var toData = pushBox.querySelector("#exe-to-data");
      if (toData) {
        toData.addEventListener("click", function () {
          var msg = pushBox.querySelector("#push-msg");
          msg.textContent = "转派中…";
          msg.style.color = "#64748b";
          post("/api/todo/reassign", {
            todo_id: todoId, role: "data",
            note: "开发无法提供，转数据组向供应商追问",
          }).then(function (r) {
            if (r.body && r.body.ok) {
              msg.textContent = "✓ 已转给数据组，这条已从你的列表移除";
              msg.style.color = "#16a34a";
              // 立刻收起弹窗并刷新：转出去的活不该还挂在自己页面上
              setTimeout(function () {
                overlay.remove();
                if (state.currentRoomid) {
                  autoSig["g:" + state.currentRoomid] = "";
                  pageGroupDetail(state.currentRoomid);
                } else {
                  autoSig["p:" + state.page] = "";
                  load();
                }
              }, 600);
            } else {
              msg.textContent = "✗ " + ((r.body && r.body.error) || "转派失败");
              msg.style.color = "#dc2626";
            }
          }).catch(function () {
            msg.textContent = "✗ 网络错误";
            msg.style.color = "#dc2626";
          });
        });
      }
    }
    var input = overlay.querySelector("#exe-input");
    var sendBtn = overlay.querySelector("#exe-send");
    var pendingUploads = []; // 已上传的佐证文件

    function addUploadChip(name, path) {
      pendingUploads.push({ name: name, path: path });
      var wrap = overlay.querySelector("#exe-uploads");
      if (!wrap) {
        wrap = document.createElement("div");
        wrap.id = "exe-uploads";
        wrap.style.cssText = "padding:0 16px;display:flex;gap:8px;flex-wrap:wrap";
        overlay.querySelector("#exe-input").parentNode.insertBefore(wrap, overlay.querySelector("#exe-input"));
      }
      var chip = document.createElement("span");
      chip.style.cssText = "font-size:12px;background:#eef4ff;color:#2563eb;border-radius:999px;padding:4px 10px";
      chip.textContent = "📎 " + name;
      wrap.appendChild(chip);
    }

    overlay.querySelector("#exe-file").addEventListener("change", function () {
      var files = this.files;
      if (!files || !files.length) return;
      for (var i = 0; i < files.length; i++) {
        (function (f) {
          var url = "/api/todo/upload/" + todoId + "/" + encodeURIComponent(f.name);
          fetch(url, { method: "POST", credentials: "same-origin", body: f })
            .then(function (r) { return r.json(); })
            .then(function (j) {
              if (j.ok) {
                addUploadChip(j.name, j.path);
                toast("已上传：" + j.name);
              } else {
                toast(j.error || "上传失败", true);
              }
            })
            .catch(function () { toast("上传失败", true); });
        })(files[i]);
      }
      this.value = "";
    });

    function addBubble(text, cls) {
      var d = document.createElement("div");
      d.className = "bubble " + cls;
      d.style.maxWidth = "100%";
      d.textContent = text;
      body.appendChild(d);
      body.scrollTop = body.scrollHeight;
    }

    function addChanges(changes) {
      if (!changes || !changes.length) return;
      var wrap = document.createElement("div");
      wrap.style.cssText = "align-self:stretch;background:#e8f7ef;border:1px solid #b7e4c9;border-radius:12px;padding:12px 14px";
      wrap.innerHTML = '<div style="font-weight:600;font-size:13px;margin-bottom:8px;color:#0f9d58">📝 改动明细</div>' +
        changes.map(function (c) {
          return '<div style="font-size:13px;margin-top:5px;color:' + (c.ok ? "#0f9d58" : "#dc2626") + '">' +
            (c.ok ? "✓ " : "× ") + esc(c.text) + "</div>";
        }).join("");
      body.appendChild(wrap);
      body.scrollTop = body.scrollHeight;
    }

    function send() {
      var q = input.value.trim();
      if (!q && pendingUploads.length) {
        q = "（上传了佐证文件：" + pendingUploads.map(function (u) { return u.name; }).join("、") + "）";
      }
      if (!q) return;
      input.value = "";
      if (pendingUploads.length) {
        var uploadsNote = pendingUploads.map(function (u) { return u.name + "（已存到 " + u.path + "）"; }).join("；");
        q += "\n[系统注：用户本次上传的佐证文件已保存到服务器：" + uploadsNote + "]";
        pendingUploads = [];
        var wrap = overlay.querySelector("#exe-uploads");
        if (wrap) wrap.innerHTML = "";
      }
      addBubble(q, "me");
      history.push({ role: "user", content: q });
      var waiting = document.createElement("div");
      waiting.className = "bubble bot";
      waiting.style.maxWidth = "100%";
      waiting.textContent = "正在处理…";
      body.appendChild(waiting);
      body.scrollTop = body.scrollHeight;
      sendBtn.disabled = true;

      post("/api/todo/execute", { todo_id: todoId, question: q, history: history }).then(function (res) {
        waiting.remove();
        if (res.body && res.body.ok) {
          addBubble(res.body.answer, "bot");
          history.push({ role: "assistant", content: res.body.answer });
          addChanges(res.body.changes);
          // 改动后刷新待办列表
          load();
        } else {
          addBubble("出错了：" + ((res.body && res.body.error) || "未知"), "bot");
        }
        sendBtn.disabled = false;
      }).catch(function (e) {
        waiting.remove();
        addBubble("发送失败：" + e.message, "bot");
        sendBtn.disabled = false;
      });
    }

    sendBtn.addEventListener("click", send);
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
    });
    overlay.querySelector("#exe-close").addEventListener("click", function () { overlay.remove(); });
    overlay.addEventListener("click", function (e) { if (e.target === overlay) overlay.remove(); });

      // 发送类待办：草稿确认 UI（修改 → 确认 → 复制 → 标记完成）
      if (/待发送|发送/.test(todo.title || "")) {
        var draftBody = String(todo.detail || "").replace(/^以下为拟发送[^：]*：\n\n/, "");
        var sendBox = document.createElement("div");
        sendBox.style.cssText = "align-self:stretch;background:#fffbeb;border:1px solid #fde68a;border-radius:12px;padding:12px 14px";
        sendBox.innerHTML =
          '<div style="font-size:13px;font-weight:600;margin-bottom:6px">📤 对内发送确认</div>' +
          '<div style="font-size:12px;color:#92400e;margin-bottom:8px">先人工核对，需要改动点「修改」；确认无误点「确认」，再「复制」，复制后才可「标记完成」。</div>' +
          '<textarea id="send-draft" readonly style="width:100%;min-height:110px;max-height:220px;resize:vertical;padding:10px 12px;' +
          'border:1px solid #e6eaf2;border-radius:8px;font-size:12.5px;font-family:inherit;line-height:1.7;background:#fafafa">' +
          esc(draftBody) + '</textarea>' +
          '<div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">' +
          '<button id="send-edit" class="btn small">✏️ 修改</button>' +
          '<button id="send-confirm" class="btn small">✓ 确认</button>' +
          '<button id="send-copy" class="btn primary small" disabled>📋 复制</button>' +
          '<button id="send-done" class="btn ok small" disabled>✓ 标记完成</button></div>' +
          '<div class="msg" id="send-msg"></div>';
        body.appendChild(sendBox);
        body.scrollTop = body.scrollHeight;

        var ta = sendBox.querySelector("#send-draft");
        var btnEdit = sendBox.querySelector("#send-edit");
        var btnConfirm = sendBox.querySelector("#send-confirm");
        var btnCopy = sendBox.querySelector("#send-copy");
        var btnDone = sendBox.querySelector("#send-done");
        var msg = sendBox.querySelector("#send-msg");
        var confirmed = false, copied = false;

        // 修改：解锁编辑，回到未确认状态
        btnEdit.addEventListener("click", function () {
          ta.readOnly = false;
          ta.style.background = "#fff";
          ta.focus();
          confirmed = false; copied = false;
          btnConfirm.disabled = false;
          btnCopy.disabled = true;
          btnDone.disabled = true;
          msg.textContent = "已进入修改状态，改完点「确认」";
          msg.className = "msg";
        });

        // 确认：锁定内容，允许复制
        btnConfirm.addEventListener("click", function () {
          ta.readOnly = true;
          ta.style.background = "#fafafa";
          confirmed = true;
          btnConfirm.disabled = true;
          btnCopy.disabled = false;
          msg.textContent = "已确认，可「复制」去企微群发送";
          msg.className = "msg ok";
        });

        // 复制：复制已确认内容，复制后允许标记完成
        btnCopy.addEventListener("click", function () {
          if (!confirmed) { toast("请先点「确认」，再复制"); return; }
          var text = ta.value;
          var done = function () {
            copied = true;
            btnDone.disabled = false;
            msg.textContent = "已复制，粘贴发送后可「标记完成」";
            msg.className = "msg ok";
          };
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(done).catch(function () { fallbackCopy(text); done(); });
          } else { fallbackCopy(text); done(); }
        });

        // 标记完成：确认过、复制过才允许
        btnDone.addEventListener("click", function () {
          if (!confirmed) { toast("请先确认内容"); return; }
          if (!copied) { toast("请先复制，再标记完成"); return; }
          var note = "已确认发送（草稿 " + ta.value.length + " 字）";
          post("/api/todos/status", { id: todoId, status: "done", note: note }).then(function () {
            toast("已标记发送完成，留痕可查");
            overlay.remove();
            load();
          });
        });
      } else {
        // 非发送类：开场白（无历史时）+ 历史渲染
        api("/api/todo/dialog/" + todoId).then(function (res) {
          var items = (res.body && res.body.items) || [];
          if (items.length) {
            items.forEach(function (d) { addBubble(d.content, d.role === "user" ? "me" : "bot"); });
            var tip = document.createElement("div");
            tip.style.cssText = "align-self:center;font-size:11.5px;color:#7b8794";
            tip.textContent = "—— 以上为之前的办理记录，可继续 ——";
            body.appendChild(tip);
            body.scrollTop = body.scrollHeight;
          } else {
            addBubble("我是这条待办的办理助手。请把需要补充的准确信息告诉我（比如供应商全称、库存数量、收款账号等），" +
              "我收集齐后会直接更新这条待办并标记完成。", "bot");
          }
          // 价格类待办：变动说明 + 确认/异议
          if (/价格变动|价格\/费用|DDP|一件代发/.test((todo.title || "") + (todo.detail || ""))) {
            var priceBox = document.createElement("div");
            priceBox.style.cssText = "align-self:stretch;background:#fff7ed;border:1px solid #fed7aa;border-radius:12px;padding:12px 14px";
            priceBox.innerHTML =
              '<div style="font-size:13px;font-weight:600;margin-bottom:6px">💰 价格变动核对</div>' +
              '<div style="font-size:12.5px;color:#344054;line-height:1.7;white-space:pre-wrap;background:#fff;border-radius:8px;padding:10px 12px;border:1px solid #f3e8d8">' +
              esc(todo.detail || "（无变动说明）") + '</div>' +
              '<div style="font-size:12px;color:#92400e;margin-top:8px">价格涉及真金白银：请核对聊天里供应商的报价原话，确认无误后再接受。</div>' +
              '<div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">' +
              '<button id="price-ok" class="btn ok small">✓ 已核对，接受价格</button>' +
              '<button id="price-no" class="btn danger small">✗ 有异议，需复核</button></div>' +
              '<div class="msg" id="price-msg"></div>';
            body.appendChild(priceBox);
            body.scrollTop = body.scrollHeight;
            priceBox.querySelector("#price-ok").addEventListener("click", function () {
              post("/api/todos/status", { id: todoId, status: "done", note: "价格已人工核对接受" }).then(function () {
                toast("价格确认完成，已留痕"); overlay.remove(); load();
              });
            });
            priceBox.querySelector("#price-no").addEventListener("click", function () {
              askNote("异议说明", "哪里有异议？找谁复核？（必填）", false).then(function (note) {
                if (note === null) return;
                post("/api/todos/status", { id: todoId, status: "rejected", note: "价格异议：" + note }).then(function () {
                  toast("已转复核"); overlay.remove(); load();
                });
              });
            });
            input.focus();
            return;
          }
          // 供应商群待确认：指认群
          if (/供应商群待确认/.test(todo.title || "")) {
            var groupBox = document.createElement("div");
            groupBox.style.cssText = "align-self:stretch;background:#f5f3ff;border:1px solid #ddd6fe;border-radius:12px;padding:12px 14px";
            groupBox.innerHTML =
              '<div style="font-size:13px;font-weight:600;margin-bottom:6px">👥 供应商群指认</div>' +
              '<div style="font-size:12.5px;color:#344054;margin-bottom:10px">系统没定位到这个供应商的群。' +
              '在企微里打开该供应商群，把群名称填到下面（群 ID 选填）。</div>' +
              '<input id="group-name" placeholder="群名称（必填）" style="width:100%;padding:10px 12px;border:1px solid #e6eaf2;border-radius:8px;font-size:13px;margin-bottom:8px">' +
              '<input id="group-id" placeholder="群 ID（可选）" style="width:100%;padding:10px 12px;border:1px solid #e6eaf2;border-radius:8px;font-size:13px">' +
              '<div style="display:flex;gap:8px;margin-top:10px">' +
              '<button id="group-bind" class="btn primary small">绑定这个群</button></div>' +
              '<div class="msg" id="group-msg"></div>';
            body.appendChild(groupBox);
            body.scrollTop = body.scrollHeight;
            groupBox.querySelector("#group-bind").addEventListener("click", function () {
              var gname = groupBox.querySelector("#group-name").value.trim();
              var gid = groupBox.querySelector("#group-id").value.trim();
              var msg = groupBox.querySelector("#group-msg");
              if (!gname) { msg.textContent = "群名称必填"; msg.className = "msg bad"; return; }
              post("/api/todo/bind_group", { todo_id: todoId, group_name: gname, room_id: gid, batch_id: todo.batch_id }).then(function (r) {
                if (r.body && r.body.ok) {
                  toast("群绑定已登记"); overlay.remove(); load();
                } else { msg.textContent = (r.body && r.body.error) || "失败"; msg.className = "msg bad"; }
              });
            });
            input.focus();
            return;
          }
          // 金山在线六表：填写核对（原先 Ota / 后端日志 / 对接表三条已并成一条）
          if (/填写金山|金山在线六表/.test(todo.title || "")) {
            var otaBox = document.createElement("div");
            otaBox.style.cssText = "align-self:stretch;background:#eff6ff;border:1px solid #bfdbfe;border-radius:12px;padding:12px 14px";
            otaBox.innerHTML =
              '<div style="font-size:13px;font-weight:600;margin-bottom:6px">📋 表格写入核对</div>' +
              '<div style="font-size:12.5px;color:#344054;line-height:1.7;white-space:pre-wrap;background:#fff;border-radius:8px;padding:10px 12px;border:1px solid #dbeafe;max-height:200px;overflow:auto">' +
              esc(todo.detail || "（无草稿内容）") + '</div>' +
              '<div style="font-size:12px;color:#1e40af;margin-top:8px">写入金山在线表为对外共享操作，请核对以上内容后再确认。</div>' +
              '<div style="display:flex;gap:8px;margin-top:10px">' +
              '<button id="ota-ok" class="btn ok small">✓ 已核对，可写入</button></div>' +
              '<div id="ota-copy" style="margin-top:10px;border-top:1px dashed #bfdbfe;padding-top:10px"></div>';
            body.appendChild(otaBox);
            body.scrollTop = body.scrollHeight;
            otaBox.querySelector("#ota-ok").addEventListener("click", function () {
              post("/api/todos/status", { id: todoId, status: "done", note: "表格草稿已人工核对，允许写入" }).then(function () {
                toast("已确认，写入执行时以本次核对为准"); overlay.remove(); load();
              });
            });
            // 未拿到多维表导入权限，导出文件也没法导入，按钮已下线。
            // 缺失的参数改由群页面的「追问草稿」生成，复制后到群里索取。
            if (todo.batch_id) {
              var box = otaBox.querySelector("#ota-copy");
              box.innerHTML =
                '<div class="muted" style="font-size:11.5px">缺失的参数会出现在该群的「追问草稿」里，' +
                "复制后到群里向供应商索取。</div>";
            }
            input.focus();
            return;
          }
          // 网盘类待办：提供网盘账号入口
          if (/网盘|归档/.test(todo.title || "")) {
            var bar = document.createElement("div");
            bar.style.cssText = "align-self:stretch;background:#eef4ff;border:1px solid #c7dbff;border-radius:12px;padding:12px 14px";
            bar.innerHTML = '<div style="font-size:13px;font-weight:600;margin-bottom:6px">📁 这条待办涉及网盘归档</div>' +
              '<div style="font-size:12.5px;color:#344054;margin-bottom:10px">归档要用你自己的网盘账号（只有「示例企业」共享目录权限）。' +
              '账号只在本机内存保留 30 分钟，不落盘，执行器领取后即焚。</div>' +
              '<button id="open-netdisk-login" class="btn primary small">提供我的网盘账号</button>' +
              '<span id="nd-status" class="muted" style="font-size:12px;margin-left:10px"></span>';
            body.appendChild(bar);
            bar.querySelector("#open-netdisk-login").addEventListener("click", function () {
              openNetdiskLogin(bar.querySelector("#nd-status"));
            });
            api("/api/netdisk/session/status").then(function (r) {
              if (r.body && r.body.active) {
                bar.querySelector("#nd-status").textContent = "已登记（" + r.body.username + "，剩 " + r.body.remaining_min + " 分钟）";
              }
            });
          }
          input.focus();
        });
      }
  }

  /* 网盘账号登录小窗：账号密码提交到云端内存会话 */
  function openNetdiskLogin(statusEl) {
    var overlay = document.createElement("div");
    overlay.style.cssText = "position:fixed;inset:0;background:rgba(16,24,40,.45);z-index:1100;" +
      "display:flex;align-items:center;justify-content:center;padding:20px";
    overlay.innerHTML =
      '<div style="background:#fff;border-radius:16px;padding:24px;width:100%;max-width:400px;box-shadow:0 20px 60px rgba(0,0,0,.3)">' +
      '<div style="font-size:15px;font-weight:600;margin-bottom:4px">网盘账号登录</div>' +
      '<div class="muted" style="font-size:12.5px;margin-bottom:16px">用你自己的网盘账号（示例企业共享目录权限）。' +
      '密码只保留在服务器内存 30 分钟，不上传给任何第三方，不写数据库。</div>' +
      '<label class="field"><span>网盘账号</span><input id="nd-user" autocomplete="username" placeholder="网盘登录账号"></label>' +
      '<label class="field"><span>网盘密码</span><input id="nd-pass" type="password" autocomplete="current-password" placeholder="网盘登录密码"></label>' +
      '<div style="display:flex;justify-content:flex-end;gap:10px;margin-top:6px">' +
      '<button id="nd-cancel" class="btn">取消</button>' +
      '<button id="nd-ok" class="btn primary">登记并开始归档</button></div>' +
      '<div class="msg" id="nd-msg"></div></div>';
    document.body.appendChild(overlay);

    overlay.querySelector("#nd-cancel").addEventListener("click", function () { overlay.remove(); });
    overlay.addEventListener("click", function (e) { if (e.target === overlay) overlay.remove(); });
    overlay.querySelector("#nd-ok").addEventListener("click", function () {
      var u = overlay.querySelector("#nd-user").value.trim();
      var p = overlay.querySelector("#nd-pass").value;
      var msg = overlay.querySelector("#nd-msg");
      if (!u || !p) { msg.textContent = "账号和密码都要填"; msg.className = "msg bad"; return; }
      msg.textContent = "正在登记…"; msg.className = "msg";
      post("/api/netdisk/session", { username: u, password: p }).then(function (r) {
        if (r.body && r.body.ok) {
          overlay.remove();
          if (statusEl) statusEl.textContent = "已登记（" + u + "，30 分钟内有效）";
          toast("网盘账号已登记，归档将在执行器下次运行时使用");
        } else {
          msg.textContent = (r.body && r.body.error) || "登记失败";
          msg.className = "msg bad";
        }
      }).catch(function (e) { msg.textContent = "网络错误：" + e.message; msg.className = "msg bad"; });
    });
    overlay.querySelector("#nd-user").focus();
  }

  /* ---------- 各页面 ---------- */

  function workflowStage(batch, items, aliases, groups) {
    var code = String(batch.code || "").toUpperCase();
    var known = (aliases || []).some(function (a) {
      return String(a.supplier_code || "").toUpperCase() === code;
    });
    var hasRoom = items.some(function (t) { return String(t.roomid || "").trim(); });
    var candidates = (groups || []).filter(function (g) {
      var label = String(g.display_name || g.group_name || g.supplier_name || "").toUpperCase();
      return (code && label.indexOf(code) >= 0) ||
        String(g.supplier_code || "").toUpperCase() === code;
    });
    if (!known) return { key: "identity", label: "待确认供应商信息", color: "#b54708" };
    if (!hasRoom) {
      return candidates.length
        ? { key: "group", label: "待确认供应商群", color: "#b54708" }
        : { key: "group", label: "等待建立或加入供应商群", color: "#b54708" };
    }
    if (items.some(function (t) { return t.status === "open"; })) {
      return { key: "review", label: "待审核资料与模板", color: "#175cd3" };
    }
    return { key: "done", label: "本轮已处理，等待新消息", color: "#027a48" };
  }

  async function copyReviewedTemplate(text, ids, batch, room, target) {
    try {
      if (!navigator.clipboard) throw new Error();
      await navigator.clipboard.writeText(text);
    } catch (_) {
      if (!fallbackCopy(text)) { toast("复制失败，请重新复制", true); return; }
    }
    if (ids.length) {
      var result = await recordTemplateCopy(ids, batch, room, target, text);
      if (!result.body.ok) return;
    }
    toast("已复制模板");
  }

  function workDialog(title, batchId) {
    var dialog = document.createElement("dialog");
    dialog.className = "work-dialog";
    dialog.setAttribute("aria-label", title + " · " + batchId);
    dialog.innerHTML = '<header class="work-dialog-head"><div><span class="batch-tag">' + esc(batchId) +
      '</span><h2>' + esc(title) + '</h2></div><button class="dialog-x" type="button" aria-label="关闭">×</button></header>' +
      '<div class="work-dialog-body" aria-live="polite">正在读取…</div><footer class="work-dialog-foot"></footer>';
    document.body.appendChild(dialog);
    dialog.addEventListener("close", function () { dialog.remove(); });
    dialog.addEventListener("click", function (e) { if (e.target === dialog) dialog.close(); });
    dialog.querySelector(".dialog-x").onclick = function () { dialog.close(); };
    dialog.showModal();
    return {node: dialog, body: dialog.querySelector(".work-dialog-body"), foot: dialog.querySelector("footer")};
  }

  async function batchEvidence(batchId) {
    var res = await api("/api/batch/evidence?batch_id=" + encodeURIComponent(batchId), {cache: "no-store"});
    if (!res.body.ok) throw new Error(res.body.error || "暂时无法读取批次资料");
    var evidence = res.body.evidence || res.body;
    if (!evidence.fingerprint || !Array.isArray(evidence.questions) || !Array.isArray(evidence.fields)) {
      throw new Error("证据清单不完整，请刷新重试");
    }
    return evidence;
  }

  async function showCollectorStatus(...elements) {
    elements = elements.filter(Boolean);
    if (!elements.length) return;
    try {
      var response = await api("/api/collector/status", {cache:"no-store"});
      var record = response.body;
      if (!record.ok || !record.state) throw new Error();
      var labels = {connected:"采集已连接", partial:"消息已同步，附件待补", error:"采集异常", stale:"采集回执已过期", unconfigured:"尚无采集回执"};
      function formatTime(stamp) {
        return Number.isFinite(stamp) && stamp > 0 ? new Date(stamp * 1000).toLocaleString("zh-CN", {hour12:false}) : "";
      }
      var checked = formatTime(record.checked_at);
      var lastSuccess = formatTime(record.last_success_at);
      var retry = formatTime(record.next_retry_at);
      var title = labels[record.state] || "采集状态未知";
      if (record.code != null && (record.state === "error" || record.state === "partial")) title += "（" + record.code + "）";
      var details = [title];
      if (record.state !== "connected" && record.message) details.push(record.message);
      if (checked) details.push("检查于 " + checked);
      if (record.state !== "connected" && lastSuccess && lastSuccess !== checked) details.push("上次拉取成功于 " + lastSuccess);
      if (retry && (record.state === "error" || record.state === "partial")) details.push("下次检查 " + retry);
      elements.forEach(function (element) {
        element.className = "collector-status" + (record.state === "connected" ? "" : " needs-check");
        element.textContent = details.join(" · ");
      });
    } catch (_) {
      elements.forEach(function (element) {
        element.className = "collector-status needs-check";
        element.textContent = "无法读取采集状态，当前仅能核对本地已有资料。";
      });
    }
  }
  setInterval(function () {
    if (!document.hidden) showCollectorStatus(...document.querySelectorAll(".collector-status"));
  }, 30000);

  async function writeCopy(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* local fallback */ }
    }
    return fallbackCopy(text);
  }

  function sourceDetails(evidence) {
    var sources = new Map((evidence.sources || []).map(function (source) { return [source.id, source]; }));
    var labels = {confirmed: "已核实", missing: "缺少", ambiguous: "待澄清", noncompliant: "不合格", review:"已收到，待内部核验", promised:"已答应提供", unavailable:"已说明无法提供"};
    return '<details class="evidence-details"><summary>查看字段与来源（' + evidence.fields.length + '）</summary><dl>' +
      evidence.fields.map(function (field) {
        var refs = (field.source_refs || []).map(function (id) {
          var src = sources.get(id);
          return src ? esc(src.label || src.id) : "";
        }).filter(Boolean);
        var value = Array.isArray(field.value) ? field.value.join("、") : field.value;
        return '<div><dt>' + esc(field.label || field.key) + (field.sku ? '<small>' + esc(field.sku) + '</small>' : '') + '</dt><dd><span class="evidence-status">' +
          esc(labels[field.status] || field.status) + '</span>' + (value ? ' ' + esc(value) : '') +
          (field.detail ? '<small>' + esc(field.detail) + '</small>' : '') +
          (refs.length ? '<small>来源：' + refs.join("、") + '</small>' : '') + '</dd></div>';
      }).join("") + "</dl></details>";
  }

  function reportRoster(evidence) {
    var selection = evidence.developer_roster_selection || {};
    var candidates = (evidence.developer_roster_candidates || []).filter(function (candidate) {
      return candidate.fingerprint && Array.isArray(candidate.skus) && candidate.skus.length;
    });
    if (selection.state === "confirmed" && candidates.some(function (c) { return c.fingerprint === selection.fingerprint; })) {
      return '<p class="roster-confirmed">已确认开发附件清单 · ' + esc(selection.sku_count) + ' 个 SKU</p>';
    }
    var conflicting = evidence.roster_conflict === true || selection.state === "stale" ||
      (evidence.roster_conflict == null && (evidence.limitations || []).some(function (s) {
        return /SKU/i.test(s) && /冲突|不一致|不相符/.test(s);
      }));
    if (!conflicting || !candidates.length) return "";
    var sources = new Map((evidence.sources || []).map(function (s) { return [s.id, s.label]; }));
    var choices = candidates.map(function (candidate) {
      var label = sources.get(candidate.source_ref) || ("开发批次附件 #" + candidate.source_seq);
      return '<label class="roster-option"><input type="radio" name="report-roster" required value="' + esc(candidate.fingerprint) +
        '"><span><strong>' + esc(label) + '</strong><small>' + esc(candidate.sku_count) + ' 个 SKU' +
        (candidate.source_sha256 ? ' · 文件指纹 ' + esc(candidate.source_sha256.slice(0,12)) : '') +
        '</small><span class="roster-skus">' + esc(candidate.skus.join('、')) + '</span></span></label>';
    }).join("");
    return '<details class="roster-check"><summary>' + (selection.state === "stale" ?
      '附件已更新，重新核对 SKU 清单' : 'SKU 清单有冲突，核对开发附件') + '</summary>' +
      '<form><fieldset><legend>选择作为本批汇报依据的附件版本</legend>' + choices +
      '</fieldset><button class="btn small" type="submit" disabled>确认采用所选清单</button></form></details>';
  }

  function showEvidencePanel(batchId, mode) {
    var titles = {questions: "复制全部追问", developer: "给开发的确认模板", report: "整理完成汇报"};
    var panel = workDialog(titles[mode], batchId);
    async function load(notice) {
      panel.body.oninput = null;
      panel.foot.innerHTML = "";
      panel.body.textContent = "正在核对当前批次资料…";
      try {
        var evidence = await batchEvidence(batchId);
        if (!panel.node.open) return;
        var allowed = new Set(["missing", "ambiguous", "noncompliant"]);
        function fieldFor(q, sku) {
          return evidence.fields.find(function (f) {
            return f.key === (q.field_key || q.key) && (f.sku || "") === sku && f.status === q.status;
          });
        }
        var questions = evidence.questions.filter(function (q) {
          var scope = q.skus && q.skus.length ? q.skus : [""];
          return allowed.has(q.status) && scope.every(function (sku) { return !!fieldFor(q, sku); }) && String(q.question || "").trim();
        });
        var text = mode === "report" ? evidence.finish_report : evidence.developer_template;
        var status = '<p class="work-notice" role="status"' + (notice ? '' : ' hidden') + '>' + esc(notice || "") + '</p>';
        var content;
        if (mode === "questions") {
          var reviewNeeded = evidence.fields.some(function (f) { return allowed.has(f.status) || f.status === "review"; });
          content = questions.length ? '<p class="work-lede">勾选要向供应商核实的字段，可先修改问法。</p>' +
            questions.map(function (q, i) {
              var f = fieldFor(q, q.skus && q.skus.length ? q.skus[0] : "");
              return '<div class="question-line"><label class="question-check"><input type="checkbox" checked data-choice="' + i +
                '"><span>' + esc(f.label || q.field_key || q.key) + (q.skus && q.skus.length ? ' · ' + esc(q.skus.join("、")) : '') + '</span></label><textarea rows="2" data-question="' + i +
                '" aria-label="' + esc((f.label || q.key) + "的问法") + '">' + esc(q.question) + '</textarea></div>';
            }).join("") : '<p class="work-empty">' + (reviewNeeded ?
              '有字段尚待核实。请先检查下方资料与来源，当前没有可复制的追问。' :
              '当前没有需要向供应商追问的字段。') + '</p>';
        } else {
          var missing = Array.from(new Set(evidence.fields.filter(function (f) { return allowed.has(f.status); })
                                       .map(function (f) { return f.label || f.key; })));
          content = (text ? '<label class="work-label">' + (mode === "report" ? "汇报正文" : "私聊确认内容") +
            '<textarea class="evidence-text" rows="8">' + esc(text) + '</textarea></label>' :
            '<p class="work-empty">当前资料不足，暂无可复制正文。</p>') +
            (mode === "report" && missing.length ? '<p class="work-note">待核实：' + esc(missing.join("、")) + '</p>' : '');
        }
        var limits = evidence.limitations || [];
        var limitsHtml = limits.length ? '<details class="evidence-details"><summary>资料核对范围（' + limits.length +
          '）</summary><ul>' + limits.map(function (v) { return '<li>' + esc(v) + '</li>'; }).join("") + '</ul></details>' : '';
        var rosterHtml = mode === "report" && ["data","admin"].includes(state.user.role) ? reportRoster(evidence) : "";
        panel.body.innerHTML = status + '<p class="collector-status">正在核对采集状态…</p>' + rosterHtml + content + limitsHtml + sourceDetails(evidence);
        showCollectorStatus(panel.body.querySelector(".collector-status"));
        var rosterForm = panel.body.querySelector(".roster-check form");
        var rosterBusy = false;
        if (rosterForm) {
          var confirmButton = rosterForm.querySelector("button");
          rosterForm.onchange = function () { confirmButton.disabled = !rosterForm.querySelector("input:checked"); };
          rosterForm.onsubmit = async function (event) {
            event.preventDefault();
            var checked = rosterForm.querySelector("input:checked");
            if (!checked || confirmButton.disabled) return;
            rosterBusy = true;
            if (button) button.disabled = true;
            confirmButton.disabled = true;
            rosterForm.querySelector("fieldset").disabled = true;
            try {
              var confirmed = await post("/api/batch/roster/confirm", {batch_id:batchId, fingerprint:checked.value, confirm:true});
              if (!panel.node.open) return;
              if (!confirmed.body.ok) throw new Error(confirmed.body.error || "清单确认失败，请核对最新附件。");
              await load("已提交清单确认，以下为最新批次资料。");
            } catch (err) {
              if (panel.node.open) await load(err.message || "无法确认清单，请核对最新资料后重试。");
            }
          };
        }
        if (mode === "questions" ? !questions.length : !text) return;
        var button = document.createElement("button");
        button.className = "btn primary";
        button.textContent = mode === "questions" ? "复制已选追问" : mode === "report" ? "复制汇报" : "复制给开发";
        panel.foot.appendChild(button);
        function selectedText() {
          if (mode !== "questions") return panel.body.querySelector(".evidence-text").value.trim();
          return Array.from(panel.body.querySelectorAll("[data-choice]:checked")).map(function (box) {
            return panel.body.querySelector('[data-question="' + box.dataset.choice + '"]').value.trim();
          }).filter(Boolean).join("\n");
        }
        panel.body.oninput = function () { button.disabled = rosterBusy || !selectedText(); };
        button.onclick = async function () {
          if (rosterBusy) return;
          button.disabled = true;
          var message = panel.body.querySelector('[role="status"]');
          try {
            var current = await batchEvidence(batchId);
            if (!panel.node.open || rosterBusy || !button.isConnected) return;
            if (evidence.fingerprint !== current.fingerprint) {
              await load("批次资料已更新，请重新核对后复制。");
              return;
            }
            if (!await writeCopy(selectedText())) throw new Error("剪贴板不可用，请选中正文手动复制。");
            message.textContent = "已复制到剪贴板";
            message.hidden = false;
          } catch (err) {
            message.textContent = err.message || "核对失败，请重试。";
            message.hidden = false;
          } finally { if (button.isConnected) button.disabled = rosterBusy || !selectedText(); }
        };
      } catch (err) {
        if (panel.node.open) panel.body.textContent = err.message || "读取失败，请稍后再试。";
      }
    }
    load("");
  }

  function batchSummaryAction(batch) {
    if (!batch) return toast("请先选择批次", true);
    showEvidencePanel(batch.id, "questions");
  }

  function showFinishReport(batchId) { showEvidencePanel(batchId, "report"); }

  function showAppMsgDialog(batchId) { showEvidencePanel(batchId, "developer"); }

  function receiptText(r) {
    if (!r) return "暂无上传回执";
    var labels = {running: "正在上传", completed: "上传完成", failed: "上传失败", interrupted: "上传中断"};
    return (labels[r.status] || "状态待核对") + " · " + (r.done || 0) + "/" + (r.total || 0) + " 个文件" +
      (r.id ? " · 回执 " + r.id : "") + (r.message ? " · " + r.message : "");
  }

  function showNamingPreview(batchId, roomid, triggerBtn, onRequested) {
    var panel = workDialog("上传网盘", batchId);
    var timer = null;
    panel.node.addEventListener("close", function () { clearTimeout(timer); }, {once: true});
    async function follow() {
      if (!panel.node.open) return;
      try {
        var res = await api("/api/netdisk/upload/receipt?batch_id=" + encodeURIComponent(batchId), {cache: "no-store"});
        if (!res.body.ok) throw new Error(res.body.error || "读取回执失败");
        var receipt = res.body.receipt;
        panel.body.textContent = receiptText(receipt);
        if (receipt && receipt.status === "running") timer = setTimeout(follow, 1800);
        if (receipt && receipt.status !== "running" && onRequested) onRequested();
      } catch (err) { panel.body.textContent = err.message || "回执查询失败，请重新打开核对。"; }
    }
    async function preview() {
      try {
        var res = await api("/api/netdisk/upload/preview?batch_id=" + encodeURIComponent(batchId), {cache: "no-store"});
        if (!res.body.ok) throw new Error(res.body.error || "无法预览上传清单");
        if (!panel.node.open) return;
        var plan = res.body, items = plan.items || [];
        var receipts = await api("/api/netdisk/upload/receipt?batch_id=" + encodeURIComponent(batchId), {cache: "no-store"});
        if (!receipts.body.ok) throw new Error(receipts.body.error || "读取回执失败");
        if (!panel.node.open) return;
        var previous = receipts.body.receipt;
        if (previous && previous.status === "running") { await follow(); return; }
        var condition = {allowed:"权限检查允许", denied:"权限检查拒绝", unknown:"尚未确定"};
        panel.body.innerHTML = '<dl class="disk-check">' +
          '<div><dt>连接</dt><dd>' + (!plan.configured ? '未配置网盘' :
                plan.connection_verified ? '已通过只读连接检查' : '已有配置，连接尚未通过核验') + '</dd></div>' +
          '<div><dt>写入条件</dt><dd>' + esc(condition[plan.writable_condition] || '尚未确定') + '</dd></div>' +
          (plan.target_exists === false && plan.check_stage === "target_missing" ?
            '<div><dt>目标目录</dt><dd>尚未建立' + (plan.parent_create_rights === "allowed" ? '；父目录允许新建文件和子目录' : '') + '</dd></div>' : '') +
          '<div><dt>本机策略</dt><dd>' + (plan.write_enabled === true ? '已允许写入' : '只读检查，禁止上传') + '</dd></div>' +
          (plan.checked_at ? '<div><dt>检查时间</dt><dd>' + esc(plan.checked_at) + '</dd></div>' : '') + '</dl>' +
          '<p class="work-lede">' + esc(plan.message || ("候选文件：" + items.length + " 个")) +
          '</p>' + (previous ? '<p class="work-note">' + esc(receiptText(previous)) + '</p>' : '') +
          (items.length ? '<ul class="upload-list">' + items.map(function (item) {
            return '<li><strong>' + esc(item.source_name) + '</strong><span>' + esc(item.destination) + '</span>' +
              (item.available === false ? '<small>' + esc(item.reason || "文件不可用") + '</small>' : '') + '</li>';
          }).join("") + '</ul>' : '');
        var can = plan.write_enabled === true && plan.configured && !plan.blocked && plan.can_upload && plan.plan_id && items.length &&
                  ["data", "admin"].includes(state.user.role);
        if (!can) return;
        var send = document.createElement("button");
        send.className = "btn primary"; send.textContent = "确认上传 " + items.length + " 个文件";
        panel.foot.appendChild(send);
        send.onclick = async function () {
          send.disabled = true;
          try {
            var posted = await post("/api/netdisk/upload/confirm", {batch_id: batchId, plan_id: plan.plan_id, confirm: true});
            if (!posted.body.ok || !posted.body.receipt) throw new Error(posted.body.error || "没有收到上传回执");
            if (!panel.node.open) return;
            panel.foot.innerHTML = "";
            panel.body.textContent = receiptText(posted.body.receipt);
            if (onRequested) onRequested();
            if (posted.body.receipt.status === "running") timer = setTimeout(follow, 1200);
          } catch (err) {
            panel.foot.innerHTML = "";
            panel.body.textContent = (err.message || "确认失败") + "。请重新打开上传预览，核实回执后再试。";
          }
        };
      } catch (err) { if (panel.node.open) panel.body.textContent = err.message || "无法预览，请稍后重试。"; }
    }
    preview();
  }

  /* AI 已审核资料：按批次汇总已经拿到的全部资料（图片/文档/表格/压缩包）。
     数据来自 /api/materials，只读展示，不需要人确认。 */
  function renderMaterialsPanel() {
    var box = document.getElementById("wf-materials");
    if (!box) return;
    // 只显示「批次快捷操作」下拉里选中的那个批次；选「全部批次」时提示先选。
    var curBatch = state.workflowBatch || "";
    if (!curBatch) {
      box.innerHTML = '<div class="card" style="padding:16px 20px">' +
        '<div style="font-size:15.5px;font-weight:600">本批已收资料</div>' +
        '<div class="muted" style="font-size:12.5px;margin-top:6px">' +
        "在上方「批次快捷操作」的下拉里选一个批次，这里就显示那个批次 已收录的资料。</div></div>";
      state.matCacheKey = "";
      state.materialsHtml = "";
      return;
    }
    // 页面每 3 秒整页重绘会重建这块 DOM，之前每次都先显示「正在汇总…」再填内容，
    // 看起来一直在抖。现在：有缓存就先用缓存同步渲染（视觉零变化），后台再静默刷新。
    if (!box.dataset.painted && state.matCacheKey === curBatch && state.materialsHtml) {
      box.innerHTML = state.materialsHtml;
      box.dataset.painted = "1";
    } else if (state.matCacheKey !== curBatch || !box.dataset.painted) {
      box.innerHTML = '<div class="muted" style="padding:14px 2px">正在汇总 AI 已拿到的资料…</div>';
    }
    if (state.matCacheKey === curBatch && state.materialsHtml) {
      box.innerHTML = state.materialsHtml;
    }
    api("/api/materials?batch_id=" + encodeURIComponent(curBatch)).then(function (res) {
      if (state.workflowBatch !== curBatch || !box.isConnected) return;
      var data = (res && res.body) || {};
      if (!data.ok) { box.innerHTML = '<div class="muted">资料汇总失败：' + esc(data.error || "") + "</div>"; return; }
      var list = (data.batches || []).filter(function (b) { return b.total > 0; });
      // 总数按「批次号+文件名」去重：一个群挂多个批次时，同一份文件会被多个批次各算一次
      var seen = {};
      list.forEach(function (b) {
        (b.items || []).forEach(function (it) {
          seen[b.batch_id + "|" + (it.name || "") + "|" + (it.size || 0)] = 1;
        });
      });
      var grand = Object.keys(seen).length;
      var iconOf = function (k) {
        return { image: "🖼", doc: "📄", excel: "📊", archive: "🗜", other: "📎" }[k] || "📎";
      };
      var kb = function (n) {
        if (!n) return "-";
        return n > 1048576 ? (n / 1048576).toFixed(1) + " MB" : (n / 1024).toFixed(0) + " KB";
      };
      var rows = list.map(function (b) {
        var c = b.counts || {};
        var bits = [];
        if (c.image) bits.push("图片 " + c.image);
        if (c.doc) bits.push("文档 " + c.doc);
        if (c.excel) bits.push("表格 " + c.excel);
        if (c.archive) bits.push("压缩包 " + c.archive);
        if (c.other) bits.push("其他 " + c.other);
        // 产品图需为正方形，宽和高均须严格大于 1000 像素。
        var specOf = function (it) {
          var out = "";
          if (it.kind === "image" && it.width && it.height) {
            var ratioOk = Math.abs(it.width / it.height - 1) <= 0.02;
            var bigOk = Math.min(it.width, it.height) > 1000;
            out += '<span class="tag" style="margin-left:2px">' + it.width + "×" + it.height + "</span>" +
              '<span class="tag ' + (ratioOk ? "ok" : "warn") + '" style="margin-left:2px" title="产品图要求比例 1:1">1:1 ' + (ratioOk ? "✓" : "✗") + "</span>" +
              '<span class="tag ' + (bigOk ? "ok" : "warn") + '" style="margin-left:2px" title="产品图的宽和高都须大于 1000 像素">&gt;1000 ' + (bigOk ? "✓" : "✗") + "</span>";
            if (it.zh === true) out += '<span class="tag warn" style="margin-left:2px" title="产品图不能含中文">图内中文 ✗</span>';
            else if (it.zh === false) out += '<span class="tag ok" style="margin-left:2px" title="图内无中文">图内中文 ✓</span>';
            if (it.same_sku === false) out += '<span class="tag warn" style="margin-left:2px" title="与首图比对疑似不同款，需人工确认">疑似不同款</span>';
          }
          if (it.doc_check) {
            var dc = it.doc_check;
            var good = dc.status === "pass";
            out += '<span class="tag ' + (good ? "ok" : "warn") + '" style="margin-left:2px" title="' + esc(dc.detail || "") + '">' +
              esc(dc.label || (good ? "核对通过" : "待确认")) + "</span>";
          }
          if (it.audit) {
            var au = it.audit;
            var auColor = au.status === "pass" ? "ok" : (au.status === "fail" ? "warn" : "muted");
            var auText = au.status === "pass" ? "✓ 合格" : (au.status === "fail" ? "✗ 不合格" : "○ 待确认");
            var auTitle = (au.issues || []).join("；") || "";
            if (auTitle) auTitle = " | " + auTitle;
            out += '<span class="tag ' + auColor + '" style="margin-left:2px" title="审核：' + esc(auText + auTitle) + '">' + esc(auText) + "</span>";
          }
          return out;
        };
        var eyeBtn = function (it, mode) {
          if (!it.msgid) return "";
          return '<button class="btn small mat-eye" data-msgid="' + esc(it.msgid) + '" data-idx="' + (it.idx || 0) +
            '" data-mode="' + (mode || "raw") + '"' +
            ' data-name="' + esc(it.ai_name || it.name) + '" style="padding:1px 7px;font-size:11.5px">👁 预览</button>';
        };
        var detail = '<div style="display:flex;gap:8px;padding:4px 0;font-size:11.5px;color:#98a2b3;border-bottom:1px solid #eef1f5">' +
          '<span style="width:18px"></span>' +
          '<span style="flex:1.15">原始文件（开发给的，原封不动存开发原始文件）</span>' +
          '<span style="width:72px;text-align:center">预览</span>' +
          '<span style="flex:1">AI 整理后（按规则命名，存供应商图片\\类目\\缩写\\SKU）</span>' +
          '<span style="width:210px">规格核对</span>' +
          '<span style="width:72px;text-align:center">预览</span>' +
          '<span style="width:60px;text-align:right">大小</span></div>' +
          (b.items || []).map(function (it) {
          return '<div style="display:flex;gap:8px;padding:5px 0;border-bottom:1px dashed #f1f3f7;font-size:12.5px;align-items:flex-start">' +
            '<span style="width:18px">' + iconOf(it.kind) + "</span>" +
            '<span style="flex:1.15;word-break:break-all;color:#667085">' + esc(it.name) + "</span>" +
            '<span style="width:72px;text-align:center">' + eyeBtn(it, "raw") + "</span>" +
            '<span style="flex:1;word-break:break-all">' + (it.ai_name ? esc(it.ai_name) : '<span class="muted">（不重命名）</span>') + "</span>" +
            '<span style="width:210px">' + (specOf(it) || '<span class="muted">-</span>') + "</span>" +
            '<span style="width:72px;text-align:center">' + eyeBtn(it, "ai") + "</span>" +
            '<span class="muted" style="width:60px;text-align:right">' + kb(it.size) + "</span></div>";
        }).join("");
        var opened = !!(state.expandedBatches && state.expandedBatches[b.batch_id]);
        return '<div style="border-bottom:1px solid #eef1f5">' +
          '<div class="mat-head" data-mat-batch="' + esc(b.batch_id) + '" style="padding:11px 4px;cursor:pointer;display:flex;gap:10px;align-items:center">' +
          '<b style="min-width:150px">' + esc(b.batch_id) + "</b>" +
          '<span class="tag">' + esc(b.supplier_code || "-") + "</span>" +
          '<span class="muted" style="flex:1">共 ' + b.total + " 个文件（" + esc(bits.join(" / ")) + "）</span>" +
          '<button type="button" class="btn small mat-arrow" style="min-width:96px">' + (opened ? "▲ 收起清单" : "▼ 展开看清单") + "</button></div>" +
          '<div data-mat-body="' + esc(b.batch_id) + '" style="padding:4px 4px 12px;display:' + (opened ? "block" : "none") + '">' +
          (detail || '<div class="muted">无明细</div>') + "</div></div>";
      }).join("");
      var html = '<div class="card" style="padding:16px 20px">' +
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap">' +
        '<div><div style="font-size:15.5px;font-weight:600">本批已收资料 · ' + esc(curBatch) + "</div>" +
        '<div class="muted" style="font-size:12.5px;margin-top:5px">' +
        (list.length ? "这个批次 AI 已经拿到并核对过 " + grand + " 个文件，只读展示，无需确认。" :
          "这个批次还没有拿到资料（群里还没发文件，或文件还在解析）。") + "</div></div></div>" +
        '<div style="margin-top:12px">' + (rows || '<div class="muted" style="padding:10px 4px">还没有拿到任何资料。</div>') + "</div></div>";
      // 只有内容真变了才写 DOM，避免 3 秒一次的无谓重排（抖动来源）
      state.matCacheKey = curBatch;
      if (state.materialsHtml !== html) {
        state.materialsHtml = html;
        box.innerHTML = html;
        box.dataset.painted = "1";
      }
      // 展开/收起由自己控制（不用 <details> 的 toggle 事件：它和 3 秒整页重绘会互相触发，
      // 表现为点了展开又自己合上）。点击只切这一个 DOM 块 + 记状态，不重绘页面。
      state.expandedBatches = state.expandedBatches || {};
      // 渲染后按 state 强制对齐一次显示态：缓存 html 可能是旧的展开状态，
      // 不强制对齐会出现「点了收起又被渲染盖回展开」。
      var applyState = function () {
        box.querySelectorAll(".mat-head").forEach(function (head) {
          var bid = head.getAttribute("data-mat-batch");
          var body = box.querySelector('[data-mat-body="' + bid + '"]');
          var arrow = head.querySelector(".mat-arrow");
          var open = !!state.expandedBatches[bid];
          if (body) body.style.display = open ? "block" : "none";
          if (arrow) arrow.textContent = open ? "▲ 收起清单" : "▼ 展开看清单";
        });
      };
      applyState();
      // 预览按钮：打开原始附件（图片放大 / PDF 渲染 / 表格），用现成的附件预览接口
      box.querySelectorAll(".mat-eye").forEach(function (btn) {
        btn.onclick = function (e) {
          if (e && e.stopPropagation) e.stopPropagation();
          openFilePreview(btn.getAttribute("data-msgid"), Number(btn.getAttribute("data-idx") || 0),
                          btn.getAttribute("data-name") || "", btn.getAttribute("data-mode") || "raw");
        };
      });
      box.querySelectorAll(".mat-head").forEach(function (head) {
        head.onclick = function () {
          var bid = head.getAttribute("data-mat-batch");
          var nowOpen = !(state.expandedBatches[bid]);
          state.expandedBatches[bid] = nowOpen;
          applyState();
        };
      });
    }).catch(function () {
      box.innerHTML = '<div class="muted">资料汇总加载失败</div>';
    });
  }

  function pageWorkflow() {
    var role = state.user && state.user.role;
    Promise.all([
      api("/api/todos?status=open&include_summaries=0"),
      api("/api/supplier/aliases"),
      api("/api/groups"),
      api("/api/batches").catch(function () { return { body: { batches: [] } }; })
    ]).then(function (all) {
      if (state.page !== "workflow") return;
      var todoBody = all[0].body || {};
      var aliasBody = all[1].body || {};
      var groupBody = all[2].body || {};
      var registryBody = (all[3] && all[3].body) || {};
      var items = todoBody.items || [];
      state.todos = items;
      var aliases = aliasBody.aliases || [];
      var groups = groupBody.groups || [];
      // 批次档案：群里声明过的全部批次（含没有待办的）。
      // 下拉与卡片以它为全集，待办只用来算每批的数量。
      var registry = registryBody.batches || [];
      var byBatch = {};
      items.forEach(function (t) {
        var bid = String(t.batch_id || "").trim();
        if (!bid || /^UNASSIGNED/i.test(bid)) return;
        (byBatch[bid] || (byBatch[bid] = [])).push(t);
      });
      var batches = Object.keys(byBatch).map(function (bid) {
        var its = byBatch[bid];
        var code = (bid.match(/^[A-Za-z]{2,8}/) || [""])[0].toUpperCase();
        var candidates = groups.filter(function (g) {
          var label = String(g.display_name || g.group_name || g.supplier_name || "").toUpperCase();
          return (code && label.indexOf(code) >= 0) ||
            String(g.supplier_code || "").toUpperCase() === code;
        });
        var stage = workflowStage({ code: code }, its, aliases, groups);
        var reg = registry.find(function (r) { return String(r.batch_id || "").toUpperCase() === bid.toUpperCase(); });
        return { id: bid, code: code, items: its, candidates: candidates, stage: stage,
                 status: (reg && reg.status) || "active",
                 hasGroup: reg ? reg.has_group !== false : true };
      }).sort(function (a, b) {
        var ao = a.items.some(function (x) { return x.status === "open"; }) ? 0 : 1;
        var bo = b.items.some(function (x) { return x.status === "open"; }) ? 0 : 1;
        return ao - bo || String(b.id).localeCompare(String(a.id));
      });
      // 把「档案里有、但当前没有待办」的批次补进来（0 条待办也要能看到进度）
      var knownIds = {};
      batches.forEach(function (b) { knownIds[b.id] = 1; });
      registry.forEach(function (r) {
        var bid = String(r.batch_id || "").trim();
        if (!bid || knownIds[bid] || /^UNASSIGNED/i.test(bid)) return;
        var code = String(r.supplier_code || (bid.match(/^[A-Za-z]{2,8}/) || [""])[0] || "").toUpperCase();
        var roomid = String(r.roomid || "");
        var candidates = groups.filter(function (g) {
          if (roomid && g.roomid === roomid) return true;
          var label = String(g.display_name || g.group_name || g.supplier_name || "").toUpperCase();
          return (code && label.indexOf(code) >= 0) || String(g.supplier_code || "").toUpperCase() === code;
        });
        var stage = workflowStage({ code: code }, [], aliases, groups);
        batches.push({ id: bid, code: code, items: [], candidates: candidates, stage: stage,
                       fromRegistry: true, status: r.status || "active",
                       hasGroup: r.has_group !== false });
      });

      var openCount = batches.reduce(function (count, batch) { return count + batch.items.length; }, 0);
      var identityCount = batches.filter(function (b) { return b.stage.key === "identity"; }).length;
      var groupCount = batches.filter(function (b) { return b.stage.key === "group"; }).length;
      // 按「有群 / 未拉群」过滤后的批次（未拉群的取不到聊天记录）
      var visibleBatches = batches.filter(function (x) {
        if (state.wfGroupFilter === "has") return x.hasGroup !== false;
        if (state.wfGroupFilter === "none") return x.hasGroup === false;
        return true;
      });
      var wfOpts = '<option value="">全部批次</option>' + visibleBatches.map(function (b) {
        return '<option value="' + esc(b.id) + '">' + esc(b.id) + '（' + b.items.length + ' 条待办）</option>';
      }).join("");
      var workflowToolbar = '<section class="card wf-toolbar"><div class="wf-toolbar-top"><h3>批次快捷操作</h3>' +
        '<label class="wf-select-label">当前批次<select id="wf-batch-select" class="wf-batch-select">' + wfOpts + '</select></label></div>' +
        '<div class="wf-toolbar-actions"><button id="wf-copy-all" class="btn primary">复制全部追问</button>' +
        (role === "developer" ? "" : '<button id="wf-dev-copy" class="btn">复制确认模板给开发</button>') +
        '<button id="wf-alias" class="btn">核实供应商缩写</button></div></section>';
      $("main").innerHTML = pageHead("批次工作流") +
        '<p id="workflow-collector-status" class="collector-status">正在核对采集状态…</p>' +
        statCards([
          { n: batches.length, l: "当前批次", t: "按批次统一处理" },
          { n: identityCount, l: "待确认供应商", t: "先处理私聊信息" },
          { n: groupCount, l: "待确认供应商群", t: "推荐后人工确认" },
          { n: openCount, l: "当前待办", t: role === "admin" ? "全员可见" : "当前岗位" }
        ]) +
        workflowToolbar +
        '<div style="display:flex;align-items:center;gap:10px;margin:14px 0 8px">' +
        '<span class="muted" style="font-size:12.5px">显示：</span>' +
        '<select id="wf-group-filter" class="btn small" style="padding:5px 10px">' +
        '<option value=""' + (state.wfGroupFilter === "" ? " selected" : "") + '>全部批次（' + batches.length + '）</option>' +
        '<option value="has"' + (state.wfGroupFilter === "has" ? " selected" : "") + '>有供应商群（' + batches.filter(function (x) { return x.hasGroup !== false; }).length + '）</option>' +
        '<option value="none"' + (state.wfGroupFilter === "none" ? " selected" : "") + '>未拉群（' + batches.filter(function (x) { return x.hasGroup === false; }).length + '）</option>' +
        '</select></div>' +
        (visibleBatches.length ? '<div class="wf-grid">' + visibleBatches.map(function (b) {
          var room = b.items.filter(function (x) { return x.roomid; })[0];
          var boundGroup = room && groups.find(function (g) { return g.roomid === room.roomid; });
          var roomLabel = boundGroup && (boundGroup.display_name || boundGroup.group_name || boundGroup.supplier_name);
          return '<article class="wf-card" data-wf-card="' + esc(b.id) + '">' +
            '<div class="wf-card-head"><div><div class="wf-code">' + esc(b.id) + '</div>' +
            '<div class="muted" style="font-size:12px">供应商缩写：' + esc(b.code || "待识别") +
            (b.hasGroup === false ? ' <span class="tag warn" title="这个批次还没有对应的供应商群，取不到聊天记录">⚠ 未拉群</span>' : "") +
            '</div></div>' +
            '<span class="wf-stage" style="color:' + b.stage.color + ';border-color:' + b.stage.color + '">' + esc(b.stage.label) + '</span></div>' +
            '<div class="wf-steps"><span class="wf-step ' + (b.stage.key === "identity" ? "now" : "ok") + '">私聊信息</span><i>→</i><span class="wf-step ' + (b.stage.key === "group" ? "now" : (room ? "ok" : "")) + '">选供应商群</span><i>→</i><span class="wf-step ' + (b.stage.key === "review" ? "now" : "") + '">模板审核</span><i>→</i><span class="wf-step">资料收尾</span></div>' +
            '<div class="wf-metrics"><span>候选群 ' + b.candidates.length + ' 个</span><span>待办 ' + b.items.length + ' 条</span></div>' +
            '<div class="wf-foot"><span class="muted">' + (room ? '已绑定：' + esc(roomLabel || '供应商群') : '尚未确认目标群') +
            (b.status === 'ready_for_upload' ? ' · <b style="color:#175cd3">✅ 已完成，等待上传</b>'
              : b.status === 'uploaded' ? ' · <b style="color:#067647">📦 已归档，待运营审核</b>'
              : b.status === 'audited' ? ' · <b style="color:#067647">✔ 运营已通过</b>' : '') + '</span>' +
            '<span style="display:flex;gap:6px">' +
            (b.status === 'active' || !b.status
              ? '<button class="btn ok small" data-wf-complete="' + esc(b.id) + '">✓ 已完成</button>' : '') +
            '<button class="btn small" data-wf-report="' + esc(b.id) + '">📋 完成汇报</button>' +
            '<button class="btn primary small" data-wf-open="' + esc(b.id) + '">查看批次流程</button></span></div>' +
            '</article>';
        }).join("") + '</div>' : emptyBox("🧭", "当前没有可进入工作流的批次。新的内部批次或私聊信息进入后会自动出现在这里。"));

      // AI 已审核资料面板：放在所有批次卡片下面，展示已经拿到的全部资料
      showCollectorStatus($("workflow-collector-status"));
      var matBox = document.createElement("div");
      matBox.id = "wf-materials";
      matBox.style.marginTop = "22px";
      $("main").appendChild(matBox);
      renderMaterialsPanel();

      var groupFilter = $("wf-group-filter");
      if (groupFilter) groupFilter.addEventListener("change", function () {
        state.wfGroupFilter = groupFilter.value;
        pageWorkflow();
      });

      var wfSelect = $("wf-batch-select");
      var selectedWorkflowBatch = function () {
        var id = wfSelect && wfSelect.value;
        return id ? batches.filter(function (b) { return b.id === id; })[0] : null;
      };
      function filterBatches() {
        var bid = wfSelect.value;
        state.workflowBatch = bid;
        document.querySelectorAll("[data-wf-card]").forEach(function (card) {
          card.hidden = !!bid && card.dataset.wfCard !== bid;
        });
        ["wf-copy-all", "wf-dev-copy"].forEach(function (id) {
          if ($(id)) { $(id).disabled = !bid; $(id).title = bid ? "" : "请先选择批次"; }
        });
        // 下拉换了批次：资料面板跟着换（只显示当前批次）
        if (typeof renderMaterialsPanel === "function") renderMaterialsPanel();
      }
      // 默认选中第一个有未完成待办的批次（batches 已按 open 优先排序），
      // 一进页面按钮就是可用状态，而不是整排灰。
      if (visibleBatches.some(function (b) { return b.id === state.workflowBatch; })) {
        wfSelect.value = state.workflowBatch;
      } else if (visibleBatches.length) {
        wfSelect.value = visibleBatches[0].id;
      }
      filterBatches();
      wfSelect.addEventListener("change", filterBatches);
      $("wf-copy-all").addEventListener("click", function () { batchSummaryAction(selectedWorkflowBatch()); });
      var wfDev = $("wf-dev-copy");
      if (wfDev) wfDev.addEventListener("click", function () {
        var b = selectedWorkflowBatch();
        if (!b) { toast("请先选择具体批次"); return; }
        showAppMsgDialog(b.id, "");
      });
      // 「复制完成汇报」按钮在每张批次卡片上（data-wf-report），顶部工具栏不再重复
      var wfAlias = $("wf-alias");
      if (wfAlias) wfAlias.addEventListener("click", function () { showAliasDialog(selectedWorkflowBatch()); });

      document.querySelectorAll("[data-wf-complete]").forEach(function (button) {
        button.addEventListener("click", function () {
          var bid = button.getAttribute("data-wf-complete");
          if (!bid) return;
          if (!confirm("确认 " + bid + " 已完成资料收集？\n\n标记后进入「等待上传 → 运营审核」，该批次不再出现在待整理里。")) return;
          post("/api/batch/complete", { batch_id: bid }).then(function (r) {
            if (r.body && r.body.ok) { toast("已标记完成，等待上传归档，随后运营审核"); pageWorkflow(); }
            else { toast((r.body && r.body.error) || "标记失败", true); }
          });
        });
      });
      document.querySelectorAll("[data-wf-report]").forEach(function (button) {
        button.addEventListener("click", function () {
          var bid = button.getAttribute("data-wf-report");
          if (bid) showFinishReport(bid);
        });
      });
      document.querySelectorAll("[data-wf-open]").forEach(function (button) {
        button.addEventListener("click", function () {
          var bid = button.getAttribute("data-wf-open");
          var found = batches.filter(function (b) { return b.id === bid; })[0];
          if (found) openWorkflowBatch(found, aliases, groups);
        });
      });
    }).catch(function () {
      $("main").innerHTML = pageHead("批次工作流", "数据读取失败") + '<div class="card">暂时无法读取生产数据，请稍后重试。</div>';
    });
  }

  function openWorkflowBatch(batch, aliases, groups) {
    var overlay = document.createElement("div");
    overlay.className = "batch-overlay";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "批次详情 " + batch.id);
    var aliasHit = (aliases || []).filter(function (a) {
      return String(a.supplier_code || "").toUpperCase() === String(batch.code || "").toUpperCase();
    })[0] || {};
    var initialName = aliasHit.supplier_name || "";
    var canManageGroup = ["admin","data"].includes(state.user.role);
    var candidateList = batch.candidates || [];
    var candidates = candidateList.map(function (g) {
      var label = g.display_name || g.group_name || g.supplier_name || g.roomid;
      var autoRegistered = String(g.source || "") === "wecom-member" || String(g.source || "") === "wecom-api";
      var groupAction = autoRegistered
        ? '<span class="tag ok">已自动录入</span>'
        : canManageGroup ? '<button type="button" class="btn small" data-wf-bind="' + esc(g.roomid) + '">确认绑定</button>' : '';
      return '<li class="batch-match"><div><strong>' + esc(label) + '</strong><small>待办 ' +
        esc(g.open_count || 0) + ' 条</small></div>' + groupAction + '</li>';
    }).join("");
    var items = batch.items || [];
    var matches = candidates ? '<ul class="batch-matches">' + candidates + '</ul>' :
      '<p class="batch-note">暂无匹配。可以先补齐供应商信息，或在企业微信加入对应群。</p>';
    var inputMode = canManageGroup ? ' required' : ' readonly';
    var picker = canManageGroup ? '<details class="batch-group-picker"><summary>从已归档群中选择</summary>' +
      '<label>搜索供应商群<input type="search" placeholder="输入群名、供应商名称或编号"></label>' +
      '<label>目标供应商群<select aria-describedby="wf-selected-group"></select></label>' +
      '<p class="batch-note" id="wf-selected-group" role="status"></p><button type="button" class="btn small" disabled>确认绑定所选群</button></details>' : '';
    var intake = '<section class="batch-section"><h3>来源私聊</h3>' +
      '<form id="wf-intake" class="batch-intake"><div class="batch-fields">' +
      '<label>供应商缩写<input' + inputMode + ' id="wf-supplier-code" value="' + esc(batch.code || "") + '"></label>' +
      '<label>供应商中文全称<input' + inputMode + ' id="wf-supplier-name" value="' + esc(initialName) + '" placeholder="' +
      (canManageGroup ? '填写私聊确认的全称' : '未登记') + '"></label>' +
      '<label>批次编号<input' + inputMode + ' id="wf-batch-id" value="' + esc(batch.id || "") + '"></label></div>' +
      (canManageGroup ? '<button id="wf-intake-save" class="btn small" type="submit">保存并匹配供应商群</button>' : '') + '</form></section>' +
      '<section class="batch-section batch-summary-row"><h3>候选供应商群</h3><div>' + matches + picker + '</div></section>';
    var todos = items.length ? renderTodos(items, true) : '<p class="batch-note">暂无待办事项。</p>';
    overlay.innerHTML = '<article class="batch-sheet"><header class="batch-head">' +
      '<div class="batch-heading"><p>批次详情</p><h2>' + esc(batch.id) + '</h2>' +
      '<div class="batch-identity"><span>供应商 ' + esc(batch.code || "未确认") + '</span><span>' +
      esc(batch.stage.label) + '</span></div></div><button type="button" class="batch-back" id="wf-close">返回列表</button></header>' +
      '<div class="batch-body"><div class="batch-command-bar"><div class="batch-commands" role="group" aria-label="批次操作">' +
      '<button type="button" id="wf-upload" class="btn primary">' + (["data","admin"].includes(state.user.role) ? '上传网盘' : '查看网盘交付') + '</button>' +
      '<button type="button" class="btn" id="wf-detail-report">查看完成汇报</button>' +
      '<button type="button" class="btn" id="wf-detail-questions">复制全部追问</button></div>' +
      '<p class="batch-receipt" id="wf-delivery-status" aria-live="polite">读取上传回执…</p></div>' +
      (state.user.role === "operations" ? "" : intake) +
      '<section class="batch-section' + (items.length ? '' : ' batch-summary-row') + '"><h3>批次事项</h3><div id="wf-todo-list">' +
      todos + '</div></section></div></article>';
    document.body.appendChild(overlay);
    overlay.querySelector("#wf-close").focus();
    overlay.querySelector("#wf-detail-report").onclick = function () { showFinishReport(batch.id); };
    overlay.querySelector("#wf-detail-questions").onclick = function () { showEvidencePanel(batch.id, "questions"); };
    overlay.addEventListener("keydown", function (event) {
      if (event.key === "Escape") { event.preventDefault(); overlay.remove(); }
    });
    overlay.querySelector("#wf-close").addEventListener("click", function () { overlay.remove(); });
    overlay.addEventListener("click", function (e) { if (e.target === overlay) overlay.remove(); });
    var intakeSave = overlay.querySelector("#wf-intake-save");
    if (intakeSave) overlay.querySelector("#wf-intake").addEventListener("submit", function (event) {
      event.preventDefault();
      if (intakeSave.disabled) return;
      var code = (overlay.querySelector("#wf-supplier-code").value || "").trim();
      var name = (overlay.querySelector("#wf-supplier-name").value || "").trim();
      var bid = (overlay.querySelector("#wf-batch-id").value || "").trim();
      if (!code || !name || !bid) { toast("缩写、中文全称、批次编号都要填", true); return; }
      intakeSave.disabled = true;
      intakeSave.textContent = "保存中…";
      post("/api/batch/intake", { supplier_code: code, supplier_name: name, batch_id: bid }).then(function (r) {
        if (r.body && r.body.ok) {
          toast("私聊信息已保存，正在刷新群候选");
          overlay.remove();
          pageWorkflow();
        } else {
          intakeSave.disabled = false;
          intakeSave.textContent = "保存并匹配供应商群";
          toast((r.body && r.body.error) || "保存失败", true);
        }
      }).catch(function () {
        intakeSave.disabled = false;
        intakeSave.textContent = "保存并匹配供应商群";
        toast("保存失败", true);
      });
    });
    async function bindGroup(roomid, button, status) {
      button.disabled = true;
      try {
        var response = await post("/api/batch/bind_group", {batch_id:batch.id, roomid:roomid});
        if (!response.body.ok) throw new Error(response.body.error || "群绑定失败");
        toast("已确认本批供应商群");
        overlay.remove();
        pageWorkflow();
      } catch (err) {
        button.disabled = false;
        if (status) status.textContent = err.message || "群绑定失败";
        else toast(err.message || "群绑定失败", true);
      }
    }
    overlay.querySelectorAll("[data-wf-bind]").forEach(function (button) {
      button.addEventListener("click", function () {
        bindGroup(button.dataset.wfBind, button);
      });
    });
    var groupPicker = overlay.querySelector(".batch-group-picker");
    if (groupPicker) {
      var search = groupPicker.querySelector("input"), select = groupPicker.querySelector("select");
      var bind = groupPicker.querySelector("button"), selectedGroup = groupPicker.querySelector("[role=status]");
      function matchingGroups() {
        var query = search.value.trim().toLowerCase();
        select.replaceChildren(new Option("选择需要绑定的群", ""));
        (groups || []).filter(function (g) {
          var names = [g.display_name,g.group_name,g.supplier_code,g.supplier_name,g.roomid];
          return !!g.roomid && names.join(" ").toLowerCase().includes(query);
        }).forEach(function (g) {
          var name = g.display_name || g.group_name || g.supplier_name || g.roomid;
          select.add(new Option(name + (g.supplier_code ? " · " + g.supplier_code : "") + " · " + g.roomid, g.roomid));
        });
        var count = select.options.length - 1;
        selectedGroup.textContent = count ? "匹配到 " + count + " 个群" : "没有符合条件的已归档群。";
        bind.disabled = true;
      }
      matchingGroups();
      search.oninput = matchingGroups;
      select.onchange = function () {
        bind.disabled = !select.value;
        selectedGroup.textContent = select.value ? "将绑定至 " + select.selectedOptions[0].text : "请先选择目标群。";
      };
      bind.onclick = async function () {
        if (!select.value || bind.disabled) return;
        select.disabled = search.disabled = true;
        await bindGroup(select.value, bind, selectedGroup);
        select.disabled = search.disabled = false;
      };
    }
    var delivery = overlay.querySelector("#wf-delivery-status");
    if (delivery) {
      var refreshDelivery = async function () {
        try {
          var result = await api("/api/netdisk/upload/receipt?batch_id=" + encodeURIComponent(batch.id), {cache:"no-store"});
          if (!result.body.ok) throw new Error();
          delivery.textContent = receiptText(result.body.receipt);
        } catch (_) { delivery.textContent = "暂时无法读取上传回执"; }
      };
      var upload = overlay.querySelector("#wf-upload");
      upload.onclick = function () { showNamingPreview(batch.id, "", upload, refreshDelivery); };
      refreshDelivery();
    }
    bindTodoActions(overlay.querySelector("#wf-todo-list"), batch.items, function () { overlay.remove(); pageWorkflow(); });
  }

  /* ---------- 供应商群 ---------- */

  function pageGroups() {
    // 运营岗位不接触供应商群：直接回首页，不给任何入口
    if (state.user.role === "operations") {
      state.page = "workflow";
      pageWorkflow();
      return;
    }
    state.currentRoomid = "";
    api("/api/groups").then(function (res) {
      var groups = (res.body && res.body.groups) || [];
      var rows = groups.map(function (g) {
        var name = g.display_name || g.roomid;
        var cnt = g.open_count || 0;
        var tag = g.supplier_code
          ? '<span class="tag" style="margin-left:6px">' + esc(g.supplier_code) + "</span>"
          : "";
        var cntHtml = cnt
          ? '<span style="color:#b42318;font-weight:600">' + cnt + " 条待办</span>"
          : '<span class="muted">暂无待办</span>';
        return '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;' +
          'padding:14px 16px;border-bottom:1px solid #eef1f5">' +
          '<div style="min-width:0"><div style="font-size:14px;font-weight:600;white-space:nowrap;' +
          'overflow:hidden;text-overflow:ellipsis">' + esc(name) + tag + "</div>" +
          '<div style="font-size:12.5px;margin-top:4px">' + cntHtml + "</div></div>" +
          '</div></div>';
      }).join("");
      $("main").innerHTML = pageHead("供应商群", "共 " + groups.length + " 个群。先看群，再看这个群下的待办。") +
        '<div class="card" style="padding:0">' +
        (rows || '<div class="muted" style="padding:16px">暂无群档案，系统会在下次自算时自动登记。</div>') +
        "</div>";
    }).catch(function () {
      $("main").innerHTML = pageHead("供应商群", "") + '<div class="card">加载失败</div>';
    });
  }

  // 六表待写入行：摊开这一批算好的行，逐行可复制。
  // 普通表格（工作日志/供应商名称/新品对接）可直接粘贴 Tab 分列的内容；
  // 多维表（Ota 奥塔表）不接受 Tab 粘贴，需要走「导出 xlsx → 导入」。
  // 写入表格：把这一批要写进四张表的内容摊开，每张表单独复制/下载。
  // 有金山应用凭证时切自动写入，没有就复制粘贴。
  function showKdocsRows(batchId, otaSheet) {
    // 奥塔是 40 个子表的多维表，每个类目字段数都不一样。必须先把目标子表定下来，
    // 再按它的真实列序生成，否则尺寸会写进「材质」这种文本列。
    var planUrl = "/api/kdocs/write/plan?batch_id=" + encodeURIComponent(batchId);
    if (otaSheet) planUrl += "&ota_sheet=" + encodeURIComponent(otaSheet);
    api(planUrl).then(function (res) {
      var body = res.body || {};
      if (!body.ok) { toast(body.error || "取写入内容失败"); return; }
      var tables = body.tables || [];
      var auto = body.write_mode === "auto";

      var blocks = tables.map(function (t) {
        var rows = t.rows || [];
        var preview = rows.slice(0, 2).map(function (r, i) {
          var cols = t.columns, vals = [];
          for (var k = 0; k < cols.length; k++) {
            var v = r[cols[k]];
            if (v !== null && v !== undefined && v !== "") vals.push(cols[k] + ":" + v);
          }
          return '<div style="font-size:12.5px;color:#475467;margin-top:4px">' +
            (rows.length > 1 ? "第" + (i + 1) + "行 " : "") + esc(vals.slice(0, 8).join("  ")) +
            (vals.length > 8 ? " …" : "") + "</div>";
        }).join("");
        var empty = rows.length === 0;
        return '<div style="border:1px solid #eef0f4;border-radius:10px;padding:12px 14px;margin-bottom:10px">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:10px">' +
          '<div><div style="font-size:14px;font-weight:500">' + esc(t.name) + '</div>' +
          '<div style="font-size:12px;color:#98a2b3;margin-top:2px">' +
          (t.start_col ? "从 " + esc(t.start_col) + " 列开始粘贴 · " : "") +
          esc(t.note || "") + '</div>' +
          (t.key === "ota"
            ? '<select class="sel" data-ota-cat style="margin-top:6px;font-size:12.5px">' +
              '<option value="">选择类目子表…</option>' +
              (body.ota_categories || []).map(function (c) {
                return '<option value="' + esc(c) + '"' +
                  (c === body.ota_sheet ? " selected" : "") + '>' + esc(c) + '</option>';
              }).join("") + '</select>'
            : "") + '</div>' +
          '<div style="white-space:nowrap">' +
          (empty ? '<span class="muted" style="font-size:12.5px">无内容</span>'
                 : '<button class="btn small" data-copy-t="' + t.key + '">复制</button> ' +
                   '<button class="btn small" data-dl-t="' + t.key + '">下载</button>') +
          '</div></div>' + preview + "</div>";
      }).join("");

      var ov = document.createElement("div");
      ov.style.cssText = "position:fixed;inset:0;background:rgba(15,23,42,.45);display:flex;"
        + "align-items:center;justify-content:center;z-index:70;padding:20px";
      ov.innerHTML = '<div style="background:#fff;border-radius:14px;width:100%;max-width:720px;'
        + 'max-height:86vh;display:flex;flex-direction:column;overflow:hidden">'
        + '<div style="padding:16px 20px;border-bottom:1px solid #eef0f4">'
        + '<div style="font-size:15px;font-weight:500">写入表格 · ' + esc(body.batch_id || "") + '</div>'
        + '<div style="font-size:12.5px;color:' + (auto ? "#0f6e56" : "#854f0b") + ';margin-top:4px">'
        + (auto ? "已配置金山应用，点「写入」可直接写进表"
                : "当前为复制模式：点复制后粘进金山表，或在金山里导入下载的文件")
        + '</div></div>'
        + '<div style="flex:1;overflow-y:auto;padding:16px 20px">'
        + '<div id="kw-result" style="display:none;margin-bottom:10px;padding:10px 12px;'
        + 'border-radius:8px;background:#f0fdf4;color:#166534;font-size:12.5px;line-height:1.7;'
        + 'white-space:pre-wrap"></div>'
        + blocks + '</div>'
        + '<div style="padding:12px 20px;border-top:1px solid #eef0f4;display:flex;gap:10px;justify-content:flex-end">'
        // 只有真配了金山应用凭证（write_mode=auto）才显示「一键写入」。
        // 公司用个人版 WPS、拿不到企业自建应用，这条路已确认走不通，
        // 平时就保持复制/下载，不再放一个点了只会报错的按钮。
        + (auto ? '<button id="kw-apply" class="btn primary small">⬆ 一键写入六表</button>' : '')
        + '<button id="kw-close" class="btn small">关闭</button></div></div>';
      document.body.appendChild(ov);
      ov.querySelector("#kw-close").addEventListener("click", function () { ov.remove(); });
      ov.addEventListener("click", function (e) { if (e.target === ov) ov.remove(); });

      // 一键写入：点一下就把当前批次的行追加进金山表，只新增不改已有。
      // 没配凭证时后端会返回明确原因和开通步骤，这里原样展示，不假装成功。
      var applyBtn = ov.querySelector("#kw-apply");
      if (applyBtn) applyBtn.addEventListener("click", function () {
        applyBtn.disabled = true;
        applyBtn.textContent = "写入中…";
        var done = function () {
          applyBtn.disabled = false;
          applyBtn.textContent = "⬆ 一键写入六表";
        };
        api("/api/kdocs/write/apply?batch_id=" + encodeURIComponent(body.batch_id || batchId))
          .then(function (r) {
            done();
            var b = r.body || {};
            var box = ov.querySelector("#kw-result");
            if (!b.ok) {
              var lines = ["❌ " + (b.error || "写入失败")];
              (b.howto || []).forEach(function (x, i) { lines.push((i + 1) + ". " + x); });
              (b.tables || []).forEach(function (t) {
                if (t.error) lines.push("· " + t.name + "：" + t.error);
              });
              if (box) {
                box.style.display = "block";
                box.style.background = "#fef2f2";
                box.style.color = "#b91c1c";
                box.textContent = lines.join("\n");
              }
              toast(b.error || "写入失败", true);
              return;
            }
            var rows = (b.tables || []).map(function (t) {
              if (t.error) return "· " + t.name + "：失败 " + t.error;
              if (t.skipped) return "· " + t.name + "：跳过（" + t.skipped + "）";
              return "· " + t.name + "：写入 " + (t.written || 0) + " 行" +
                (t.row ? "，从第 " + t.row + " 行开始" : "");
            });
            if (box) {
              box.style.display = "block";
              box.textContent = "✅ 已写入 " + (b.written || 0) + " 行，只新增未改动已有内容\n" +
                rows.join("\n");
            }
            toast("已写入 " + (b.written || 0) + " 行");
          })
          .catch(function () { done(); toast("写入请求失败", true); });
      });

      var byKey = {};
      tables.forEach(function (t) { byKey[t.key] = t; });

      // 选好类目子表后重新拉一次计划，按该子表的真实列序生成
      var catSel = ov.querySelector("[data-ota-cat]");
      if (catSel) catSel.addEventListener("change", function () {
        var v = catSel.value;
        ov.remove();
        showKdocsRows(batchId, v);
      });

      function flash(btn, text) {
        var old = btn.textContent;
        btn.textContent = text;
        setTimeout(function () { btn.textContent = old; }, 1500);
      }

      Array.prototype.forEach.call(ov.querySelectorAll("[data-copy-t]"), function (btn) {
        btn.addEventListener("click", function () {
          var t = byKey[btn.getAttribute("data-copy-t")];
          if (!t) return;
          var text = t.tsv || "";
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(function () { flash(btn, "已复制"); })
              .catch(function () { fallbackCopy(text); flash(btn, "已复制"); });
          } else { fallbackCopy(text); flash(btn, "已复制"); }
        });
      });

      Array.prototype.forEach.call(ov.querySelectorAll("[data-dl-t]"), function (btn) {
        btn.addEventListener("click", function () {
          var t = byKey[btn.getAttribute("data-dl-t")];
          if (!t) return;
          // 前端拼 CSV（带 BOM，Excel 直接能开），避免多一个后端接口
          var lines = [t.columns.join(",")].concat((t.rows || []).map(function (r) {
            return t.columns.map(function (c) {
              var v = r[c];
              if (v === null || v === undefined) return "";
              var s = String(v).replace(/"/g, '""');
              return /[",\n]/.test(s) ? '"' + s + '"' : s;
            }).join(",");
          }));
          var csv = "\ufeff" + lines.join("\r\n");
          var blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
          var a = document.createElement("a");
          a.href = URL.createObjectURL(blob);
          a.download = (body.batch_id || "batch") + "-" + t.key + ".csv";
          a.click();
          setTimeout(function () { URL.revokeObjectURL(a.href); }, 2000);
          flash(btn, "已下载");
        });
      });
    }).catch(function () { toast("取写入内容失败"); });
  }

  // 供应商缩写 ↔ 中文名称：开发在群里只发缩写（供应商：GBSUC），
  // 中文全称要私聊问；问到后存进名单，下次同缩写直接查，不再重复问。
  function showAliasDialog(batch) {
    var panel = workDialog("核实供应商缩写", batch ? batch.id : "供应商名单");
    var saved = false;
    panel.node.addEventListener("close", function () {
      if (saved && state.page === "workflow") pageWorkflow();
    }, {once:true});

    function pendingRow(entry, batchId) {
      var code = esc(entry.supplier_code);
      return '<form class="alias-row" data-code="' + code + '" data-batch="' + esc(batchId) + '">' +
        '<div><strong>' + code + '</strong><small>批次 ' + esc(batchId) + '</small></div>' +
        '<label>供应商中文全称<input class="alias-name" required placeholder="填写已向开发核实的全称"></label>' +
        '<div class="alias-actions"><button type="button" class="btn small alias-ask">复制核实问句</button>' +
        '<button type="submit" class="btn primary small">保存全称</button></div>' +
        '<span class="alias-result" role="status"></span></form>';
    }
    function knownRow(entry) {
      return '<div class="alias-known"><strong>' + esc(entry.supplier_code) + '</strong><span>' +
        esc(entry.supplier_name) + '</span>' + (entry.note ? '<small>' + esc(entry.note) + '</small>' : '') + '</div>';
    }

    async function load(notice) {
      panel.body.textContent = "正在读取供应商名单…";
      try {
        var res = await api("/api/supplier/aliases", {cache:"no-store"});
        if (!res.body.ok) throw new Error(res.body.error || "暂时无法读取供应商名单");
        if (!panel.node.open) return;
        var missing = res.body.missing || [], known = res.body.aliases || [];
        var matches = function (item) {
          return Boolean(batch && (item.batch_ids || [item.batch_id]).includes(batch.id));
        };
        var currentKnown = known.find(matches);
        var currentMissing = missing.find(matches);
        var others = missing.filter(function (item) { return item !== currentMissing; });
        var current = "";
        if (batch) {
          current = '<section><h3>当前批次</h3>' + (currentKnown ? knownRow(currentKnown) :
            currentMissing ? pendingRow(currentMissing, batch.id) :
            '<p class="work-note">暂未查到此批次的供应商缩写，请在批次详情中核对来源信息。</p>') + '</section>';
        }
        var pending = others.length ? others.map(function (item) { return pendingRow(item, item.batch_id); }).join("") :
          '<p class="work-note">没有待核实的缩写。</p>';
        panel.body.innerHTML = (notice ? '<p class="work-note" role="status">' + esc(notice) + '</p>' : '') +
          current + (batch ? '<details class="evidence-details"><summary>其他待核实（' + others.length + '）</summary>' +
          pending + '</details>' : '<section><h3>待核实</h3>' + pending + '</section>') +
          '<details class="evidence-details"><summary>已登记（' + known.length + '）</summary>' +
          (known.map(knownRow).join("") || '<p class="work-note">暂无登记。</p>') + '</details>';
        panel.body.querySelectorAll(".alias-row").forEach(function (form) {
          var code = form.dataset.code, batchId = form.dataset.batch;
          var result = form.querySelector(".alias-result");
          form.querySelector(".alias-ask").onclick = async function () {
            var ok = await writeCopy("请确认批次 " + batchId + " 的供应商缩写 " + code + " 对应的中文全称。");
            result.textContent = ok ? "已复制，可发给开发核实。" : "复制失败，请重新点击。";
          };
          form.onsubmit = async function (event) {
            event.preventDefault();
            var input = form.querySelector(".alias-name"), name = input.value.trim();
            if (!name) { result.textContent = "请填写已核实的中文全称。"; input.focus(); return; }
            var submit = form.querySelector('[type="submit"]');
            submit.disabled = true;
            result.textContent = "正在保存…";
            try {
              var response = await post("/api/supplier/alias", {supplier_code:code, supplier_name:name});
              if (!response.body.ok) throw new Error(response.body.error || "保存失败");
              saved = true;
              if (panel.node.open) await load("已登记 " + code + " 对应的中文全称。");
              else if (state.page === "workflow") pageWorkflow();
            } catch (err) {
              result.textContent = err.message || "保存失败，请重试。";
              submit.disabled = false;
            }
          };
        });
      } catch (err) {
        if (!panel.node.open) return;
        panel.body.innerHTML = '<p class="work-note" role="alert">' + esc(err.message || "暂时无法读取供应商名单") +
          '</p><button type="button" class="btn alias-retry">重新读取</button>';
        panel.body.querySelector(".alias-retry").onclick = function () { load(); };
      }
    }
    load();
  }

  function pageGroupDetail(roomid) {
    state.currentRoomid = roomid;
    api("/api/group/" + encodeURIComponent(roomid)).then(function (res) {
      if (state.currentRoomid !== roomid) return;
      if (!res.body || !res.body.ok) { toast("群档案不存在"); return; }
      var g = res.body.group || {};
      var items = res.body.todos || [];
      state.todos = items;
      var title = g.group_name || g.supplier_name || ("群 " + String(roomid).slice(0, 12));
      var sub = (g.supplier_code ? "供应商 " + g.supplier_code + " · " : "") + "共 " + items.length + " 条待办";
      $("main").innerHTML = pageHead(title, sub) +
        '<div style="margin-bottom:12px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">' +
        '<button class="btn small" id="back-groups">← 返回群列表</button>' +
        '<span id="archive-tip" style="font-size:12.5px"></span></div>' +
        '<div id="draft-box"></div>' +
        '<div id="todo-list">' + renderTodos(items, false) + "</div>";
      $("back-groups").addEventListener("click", function () {
        state.currentRoomid = "";
        state.page = "groups";
        render();
      });
      bindTodoActions();

      // 两个交付出口各自的状态：网盘归档（人工标记）、六表写入（写后回写）
      var arc = res.body.archive || {};
      var arcTip = $("archive-tip");
      var batchForArchive = (items[0] && items[0].batch_id) || "";
      if (arcTip && batchForArchive) {
        var upDone = arc.status === "uploaded";
        var upDoing = arc.status === "requested";
        var kdDone = arc.kdocs_status === "written";
        var chip = function (state, label) {
          var style = state === "done"
            ? "background:#dcfce7;color:#15803d;border:1px solid #86efac"
            : state === "doing"
              ? "background:#dbeafe;color:#1d4ed8;border:1px solid #93c5fd"
              : "background:#fef3c7;color:#92400e;border:1px solid #fcd34d";
          var mark = state === "done" ? "✓ " : state === "doing" ? "… " : "○ ";
          return '<span style="display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px;' +
            style + '">' + mark + label + "</span>";
        };
        arcTip.innerHTML =
          '<span class="muted" style="margin-right:6px">交付状态</span>' +
          chip(upDone ? "done" : upDoing ? "doing" : "pending",
               upDoing ? "历史归档申请" : "历史归档") +
          '<span style="width:6px;display:inline-block"></span>' +
          chip(kdDone ? "done" : "pending", "六表写入") +
          (arc.updated_at
            ? '<span class="muted" style="margin-left:8px;font-size:11.5px">' + esc(arc.updated_at) + "</span>"
            : "");
        if (arc.note && !upDone) {
          var note = document.createElement("span");
          note.className = "muted"; note.textContent = arc.note; arcTip.appendChild(note);
        }
        if (state.user.role !== "developer" && !upDone && !upDoing) {
          var okBtn = document.createElement("button");
          okBtn.className = "btn primary small";
          okBtn.textContent = "⬆ 开始上传网盘";
          okBtn.style.marginLeft = "8px";
          okBtn.addEventListener("click", function () {
            showNamingPreview(batchForArchive, roomid, okBtn);
          });
          arcTip.appendChild(okBtn);
        }
        // 六表待写入行：把这一批算好的行摊开后可逐行复制，
        // 多维表（Ota/奥塔表）不接受 Tab 粘贴，那边要配合「导出 xlsx」导入。
        if (batchForArchive && state.user.role !== "developer") {
          var rowBtn = document.createElement("button");
          rowBtn.className = "btn small";
          rowBtn.textContent = "📋 六表待写入行";
          rowBtn.style.marginLeft = "8px";
          rowBtn.addEventListener("click", function () {
            showKdocsRows(batchForArchive);
          });
          arcTip.appendChild(rowBtn);
        }
        // 发确认模版给开发（应用推送，全自动）
        if (batchForArchive && state.user.role !== "developer") {
          var msgBtn = document.createElement("button");
          msgBtn.className = "btn small";
          msgBtn.textContent = "📋 复制确认模版给开发";
          msgBtn.style.marginLeft = "8px";
          msgBtn.addEventListener("click", function () {
            showAppMsgDialog(batchForArchive, roomid);
          });
          arcTip.appendChild(msgBtn);
        }
      }

      var batchIds = Array.from(new Set(items.map(function (t) { return t.batch_id; }).filter(Boolean)));
      var box = $("draft-box");
      if (box && batchIds.length) {
        box.innerHTML = '<section class="card group-questions"><h3>供应商追问</h3></section>';
        batchIds.forEach(function (id) {
          var button = document.createElement("button");
          button.className = "btn small";
          button.textContent = id + " · 复制全部追问";
          button.onclick = function () { showEvidencePanel(id, "questions"); };
          box.firstChild.appendChild(button);
        });
      }
    }).catch(function () { toast("加载失败"); });
  }

  function showGroupEdit(roomid, onSaved) {
    api("/api/group/" + encodeURIComponent(roomid)).then(function (res) {
      if (state.currentRoomid !== roomid) return;
      if (!res.body || !res.body.ok) { toast("群档案不存在"); return; }
      var g = res.body.group || {};
      var ov = document.createElement("div");
      ov.style.cssText = "position:fixed;inset:0;background:rgba(15,23,42,.45);display:flex;" +
        "align-items:center;justify-content:center;z-index:60;padding:20px";
      ov.innerHTML =
        '<div style="background:#fff;border-radius:14px;width:100%;max-width:460px;padding:22px 24px">' +
        '<div style="font-size:15px;font-weight:600;margin-bottom:4px">修正群档案</div>' +
        '<div style="font-size:12.5px;color:#667085;margin-bottom:14px">' +
        "系统自动识别的结果可能不准（比如识别成代码），改正后不会被下次自动登记覆盖。</div>" +
        '<label style="font-size:12.5px;color:#344054">群名称（界面显示用）</label>' +
        '<input id="g-name" value="' + esc(g.group_name || "") + '" placeholder="例如 苏州水源-25年冬款" ' +
        'style="width:100%;padding:9px 11px;border:1px solid #e6eaf2;border-radius:8px;font-size:13px;margin:4px 0 12px">' +
        '<label style="font-size:12.5px;color:#344054">供应商名称</label>' +
        '<input id="g-sup" value="' + esc(g.supplier_name || "") + '" placeholder="例如 示例供应商f237" ' +
        'style="width:100%;padding:9px 11px;border:1px solid #e6eaf2;border-radius:8px;font-size:13px;margin:4px 0 12px">' +
        '<label style="font-size:12.5px;color:#344054">供应商代码</label>' +
        '<input id="g-code" value="' + esc(g.supplier_code || "") + '" placeholder="例如 VDBW" ' +
        'style="width:100%;padding:9px 11px;border:1px solid #e6eaf2;border-radius:8px;font-size:13px;margin:4px 0 16px">' +
        '<div style="display:flex;gap:8px;justify-content:flex-end">' +
        '<button id="g-cancel" class="btn small">取消</button>' +
        '<button id="g-save" class="btn primary small">保存</button></div></div>';
      document.body.appendChild(ov);
      ov.querySelector("#g-cancel").addEventListener("click", function () { ov.remove(); });
      ov.addEventListener("click", function (e) { if (e.target === ov) { ov.remove(); } });
      ov.querySelector("#g-save").addEventListener("click", function () {
        post("/api/group/update", {
          roomid: roomid,
          group_name: ov.querySelector("#g-name").value,
          supplier_name: ov.querySelector("#g-sup").value,
          supplier_code: ov.querySelector("#g-code").value
        }).then(function (r) {
          if (r.body && r.body.ok) { ov.remove(); toast("已保存"); onSaved(); }
          else { toast((r.body && r.body.error) || "保存失败"); }
        });
      });
    });
  }

  function pageAllTodos() {
    api("/api/todos?status=open&include_summaries=0&role=all").then(function (res) {
      var items = (res.body && res.body.items) || [];
      state.todos = items;
      var byRole = { developer: 0, operations: 0, data: 0 };
      items.forEach(function (t) { byRole[t.role] = (byRole[t.role] || 0) + 1; });

      var opts = '<option value="all">全部岗位（' + items.length + " 条）</option>" +
        '<option value="developer"' + (state.filter === "developer" ? " selected" : "") + ">开发（" + byRole.developer + " 条）</option>" +
        '<option value="data"' + (state.filter === "data" ? " selected" : "") + ">数据（" + byRole.data + " 条）</option>";

      var shown = state.filter === "all" ? items : items.filter(function (t) { return t.role === state.filter; });

      $("main").innerHTML = pageHead("全员待办", "共 " + items.length + " 条，按岗位可筛选") +
        statCards([
          { n: items.length, l: "全部待办" },
          { n: byRole.developer, l: "开发", t: "找开发要信息" },
          { n: byRole.data, l: "数据", t: "数据组跟进" }
        ]) +
        '<div class="filter-select"><label class="sel-label">选择岗位</label>' +
        '<select id="role-select" class="sel">' + opts + "</select></div>" +
        renderTodos(shown, true);

      $("role-select").addEventListener("change", function () {
        state.filter = this.value;
        pageAllTodos();
      });
      bindTodoActions();
    });
  }

  /* 已处理批次：0 条待办、0 条追问的批次都在这里，点「还原」回到批次工作流。 */
  function pageArchived() {
    api("/api/batches/archived").then(function (res) {
      var data = (res && res.body) || {};
      var list = data.batches || [];
      var rows = list.map(function (b) {
        var st = { ready_for_upload: "已完成待上传", uploaded: "已归档待审核", audited: "运营已通过" }[b.status] || "无待办";
        return '<tr data-bid="' + esc(b.batch_id) + '">' +
          "<td><b>" + esc(b.batch_id) + "</b></td>" +
          '<td><span class="tag">' + esc(b.supplier_code || "-") + "</span></td>" +
          "<td>" + esc(b.distribution || "-") + "</td>" +
          '<td><span class="tag ok">' + esc(st) + "</span></td>" +
          '<td class="muted" style="font-size:12px">' + esc((b.last_seen || "").slice(0, 16) || "-") + "</td>" +
          '<td style="text-align:right"><button class="btn small mat-restore" data-bid="' + esc(b.batch_id) + '">↩ 还原到工作流</button></td></tr>';
      }).join("");
      var body = list.length
        ? '<table class="fp-table" style="width:100%"><tr><th>批次</th><th>供应商</th><th>分销</th><th>状态</th><th>最近活动</th><th></th></tr>' + rows + "</table>"
        : '<div class="muted" style="padding:24px 4px">还没有已处理的批次。批次处理完（待办清零）后会自动出现在这里。</div>';
      $("main").innerHTML = pageHead("已处理批次", "待办和追问都清干净的批次会收到这里；有问题点「还原」就回到批次工作流") +
        '<div class="card" style="padding:16px 20px">' +
        '<div class="muted" style="font-size:12.5px;margin-bottom:10px">当前共 ' + list.length + " 个已处理批次</div>" +
        body + "</div>";
      document.querySelectorAll(".mat-restore").forEach(function (btn) {
        btn.addEventListener("click", function () {
          var bid = btn.getAttribute("data-bid");
          if (!confirm("把 " + bid + " 还原到批次工作流？\n\n还原后它会重新出现在「批次工作流」里，等待办和追问重新计算。")) return;
          post("/api/batch/restore", { batch_id: bid }).then(function (r) {
            if (r.body && r.body.ok) { toast(bid + " 已还原到批次工作流"); pageArchived(); }
            else { toast((r.body && r.body.error) || "还原失败", true); }
          });
        });
      });
    });
  }


  function sendChat() {
    var q = $("q").value.trim();
    if (!q) return;
    var btn = $("send");
    btn.disabled = true;
    var box = $("chat");
    box.innerHTML += '<div class="bubble me">' + esc(q) + "</div>" +
      '<div class="bubble bot" id="waiting">正在想…</div>';
    box.scrollTop = box.scrollHeight;
    post("/api/feedback/ask", { question: q }).then(function (res) {
      var w = $("waiting"); if (w) w.remove();
      if (res.body && res.body.ok) {
        box.innerHTML += '<div class="bubble bot">' + esc(res.body.answer) + "</div>";
        var changes = res.body.changes || [];
        if (changes.length) {
          var lines = changes.map(function (c) {
            return '<div style="font-size:13px;margin-top:5px;color:' + (c.ok ? "#0f9d58" : "#dc2626") + '">' +
              (c.ok ? "✓ " : "× ") + esc(c.text) + "</div>";
          }).join("");
          box.innerHTML += '<div class="bubble bot" style="background:#e8f7ef;border:1px solid #b7e4c9">' +
            '<b style="font-size:13px">已执行改动</b>' + lines +
            '<div style="font-size:12px;color:#7b8794;margin-top:7px">以上已记入「我的改动」，管理员也能看到。</div></div>';
        }
        $("q").value = "";
        load();
      } else {
        box.innerHTML += '<div class="bubble bot">出错了：' + esc((res.body && res.body.error) || "未知") + "</div>";
      }
      box.scrollTop = box.scrollHeight;
      btn.disabled = false;
    }).catch(function (e) {
      var w = $("waiting"); if (w) w.remove();
      toast("发送失败：" + e.message, true);
      btn.disabled = false;
    });
  }

  function pageMessages() {
    var scope = state.msgScope || "group";
    var target = state.msgTarget || "";
    // 私聊要传 user（按人名匹配），群聊传 roomid
    var msgUrl = "/api/messages?limit=200&scope=" + encodeURIComponent(scope)
      + (target ? (scope === "direct" ? "&user=" : "&roomid=") + encodeURIComponent(target) : "");
    api("/api/messages/contacts").then(function (cres) {
      var contacts = (cres && cres.body && cres.body.ok) ? cres.body : { groups: [], direct: [] };
    api(msgUrl).then(function (res) {
      if (res.body && res.body.ok === false) {
        $("main").innerHTML = pageHead("消息记录", "") + emptyBox("🔒", res.body.error);
        return;
      }
      var items = (res.body && res.body.items) || [];
      var rows = items.map(function (m) {
        var atts = (m.attachments || []).map(function (a, i) {
          var icon = a.type === "image" ? "🖼" : a.type === "video" ? "🎬" : a.type === "voice" ? "🎤" : "📄";
          var size = a.size_text ? '<span class="muted" style="font-size:11.5px">' + esc(a.size_text) + "</span>" : "";
          var name = a.name || (a.label || "附件");
          return '<div class="attach-item" data-msgid="' + esc(m.msgid) + '" data-idx="' + i + '" data-name="' + esc(name) + '">' +
            '<span class="attach-ico">' + icon + "</span>" +
            '<div class="attach-info"><div class="attach-name">' + esc(name) + "</div>" +
            '<div class="attach-sub">' + esc(a.label || "") + " " + size + "</div></div>" +
            '<span class="attach-open">查看 →</span></div>';
        }).join("");
        var text = m.text ? '<div class="msg-text">' + esc(m.text) + "</div>" : "";
        return '<div class="msg-row">' +
          '<div class="msg-meta"><span class="tag">' + esc(m.time) + "</span>" +
          '<span class="tag role-data">' + esc(m.from) + "</span>" +
          (m.type && m.type !== "text" ? '<span class="tag">' + esc(m.type) + "</span>" : "") + "</div>" +
          text + atts + "</div>";
      }).join("");

      var sub = scope === "direct" ? "私聊记录 · 与开发/同事的一对一对话"
        : scope === "group" ? "群聊记录 · 开发和数据共享查看，运营不在该群"
        : "全部聊天记录";
      // 0 条消息也要把筛选栏画出来：否则进了空群就退不出去。
      var listHtml = items.length
        ? rows
        : '<div style="padding:38px 20px;text-align:center;color:#98a2b3">'
          + '<div style="font-size:34px;margin-bottom:8px">📭</div>'
          + '<div style="font-size:13px">这个群已加入，但还没采到聊天记录</div>'
          + '<div style="font-size:12px;margin-top:6px;color:#c0c6cf">'
          + '新消息进来后 3~9 秒会自动出现，不用刷新</div></div>';
      $("main").innerHTML = pageHead("消息记录", sub) + msgFilterBar(contacts, scope, target) +
        '<div class="msg-layout"><div class="card msg-list">' + listHtml + "</div>" +
        '<div class="card msg-preview" id="msg-preview"><div class="preview-empty">← 点左侧附件查看文件详情</div></div></div>';
      bindMsgFilter();

      // 附件点击 → 右侧预览
      document.querySelectorAll(".attach-item").forEach(function (el) {
        el.addEventListener("click", function () {
          var msgid = el.dataset.msgid, idx = el.dataset.idx;
          var name = el.dataset.name || "";
          var prev = $("msg-preview");
          prev.innerHTML = '<div class="preview-loading">加载中…</div>';
          var url = "/api/attachment/" + encodeURIComponent(msgid) + "/" + idx;
          // 图片直接内嵌预览，其他给下载链接 + 详情
          fetch("/api/attachment/" + encodeURIComponent(msgid) + "/" + idx, { credentials: "same-origin" })
            .then(function (r) {
              var ct = r.headers.get("Content-Type") || "";
              if (ct.indexOf("image") === 0) {
                return r.blob().then(function (b) {
                  var objectUrl = URL.createObjectURL(b);
                  prev.innerHTML = '<div class="preview-img-wrap"><img id="preview-main-img" src="' + objectUrl + '" alt="预览" title="双击放大"></div>' +
                    '<div class="preview-detail">图片附件 · ' + (b.size > 1024 ? (b.size/1024).toFixed(1)+" KB" : b.size+" B") + ' · <span style="color:#2563eb">双击图片可放大</span></div>';
                  var img = prev.querySelector("#preview-main-img");
                  img.addEventListener("dblclick", function () { openLightbox(objectUrl); });
                });
              }
              var isXlsx = /\.(xlsx|xls)$/i.test(name);
              var isArchive = /\.(zip|rar|7z|tar|tgz|gz|bz2|xz)$/i.test(name);
              prev.innerHTML = '<div class="preview-empty"><div style="font-size:40px;margin-bottom:10px">📄</div>' +
                '<div style="font-weight:600">' + esc(name || "文件附件") + '</div>' +
                '<div class="muted" style="margin:8px 0 16px">' + (isXlsx || isArchive ? "可预览内容（放大窗口）" : "图片可直接预览，文件请点击下方下载") + '</div>' +
                (isXlsx || isArchive ? '<button id="file-preview-btn" class="btn primary small" style="display:block;margin:0 auto 12px">👁 预览内容（放大）</button>' : "") +
                '<a class="btn small" href="' + url + '" download>下载文件</a></div>';
              var pvBtn = prev.querySelector("#file-preview-btn");
              if (pvBtn) pvBtn.addEventListener("click", function () { openFilePreview(msgid, idx, name); });
            })
            .catch(function () {
              prev.innerHTML = '<div class="preview-empty">预览失败，文件可能尚未下载到服务器</div>';
            });
        });
      });
    });
    });
  }

  // 消息记录页的筛选栏：先选类型（群聊/私聊/全部），再选具体对象
  function msgFilterBar(contacts, scope, target) {
    var groups = contacts.groups || [];
    var directs = contacts.direct || [];
    var typeOpts = [
      { v: "group", t: "群聊" },
      { v: "direct", t: "私聊" },
      { v: "all", t: "全部" },
    ].map(function (o) {
      return '<option value="' + o.v + '"' + (scope === o.v ? " selected" : "") + ">" + o.t + "</option>";
    }).join("");
    var list = scope === "direct" ? directs.map(function (d) {
      // value 用原始 from_user（raw），显示用规范名 + 岗位
      var raw = d.raw || d.name;
      var label = d.name + (d.role ? " · " + d.role : "") + "（" + d.count + " 条）";
      return '<option value="' + esc(raw) + '"' + (target === raw ? " selected" : "") + ">"
        + esc(label) + "</option>";
    }) : groups.map(function (g) {
      return '<option value="' + esc(g.roomid) + '"' + (target === g.roomid ? " selected" : "") + ">"
        + esc(g.name) + "（" + g.count + " 条）</option>";
    });
    var targetOpts = '<option value=""' + (target ? "" : " selected") + ">全部" + (scope === "direct" ? "联系人" : "群") + "</option>"
      + list.join("");
    return '<div class="card" style="display:flex;gap:12px;align-items:center;margin-bottom:12px;padding:12px 16px">'
      + '<span class="muted" style="font-size:13px">查看</span>'
      + '<select id="msg-scope" style="padding:6px 10px;border:1px solid #d8dde6;border-radius:8px;font-size:13px">' + typeOpts + "</select>"
      + '<select id="msg-target" style="padding:6px 10px;border:1px solid #d8dde6;border-radius:8px;font-size:13px;min-width:220px">' + targetOpts + "</select>"
      + '<span class="muted" style="font-size:12.5px;margin-left:auto">共 ' + (scope === "direct" ? directs.length + " 位联系人" : groups.length + " 个群") + "</span>"
      + "</div>";
  }

  function bindMsgFilter() {
    var sc = $("msg-scope"), tg = $("msg-target");
    if (sc) sc.addEventListener("change", function () {
      state.msgScope = sc.value;
      state.msgTarget = "";      // 换类型时对象清空，避免拿群 id 去筛私聊
      pageMessages();
    });
    if (tg) tg.addEventListener("change", function () {
      state.msgTarget = tg.value;
      pageMessages();
    });
  }


  /* ---------- 附件大窗预览与图片灯箱 ---------- */
  function openLightbox(src) {
    var lb = document.createElement("div");
    lb.style.cssText = "position:fixed;inset:0;background:rgba(15,23,42,.92);z-index:1300;display:flex;align-items:center;justify-content:center;cursor:zoom-out";
    lb.innerHTML = '<img src="' + src + '" style="max-width:94vw;max-height:94vh;box-shadow:0 20px 60px rgba(0,0,0,.5)" alt="放大查看">';
    lb.addEventListener("click", function () { lb.remove(); });
    lb.addEventListener("dblclick", function (e) { e.stopPropagation(); });
    document.body.appendChild(lb);
  }

  function openFilePreview(msgid, idx, name, mode) {
    var ov = document.createElement("div");
    ov.style.cssText = "position:fixed;inset:0;background:rgba(16,24,40,.55);z-index:1200;display:flex;align-items:center;justify-content:center;padding:24px";
    ov.innerHTML = '<div style="background:#fff;border-radius:16px;width:100%;max-width:1100px;height:86vh;display:flex;flex-direction:column;box-shadow:0 24px 64px rgba(0,0,0,.35);overflow:hidden">' +
      '<div style="display:flex;justify-content:space-between;align-items:center;padding:14px 20px;border-bottom:1px solid #eef0f4">' +
      '<div style="font-weight:600;font-size:14px">📎 ' + esc(name || "附件预览") + '</div>' +
      '<button id="fp-close" class="btn small">关闭</button></div>' +
      '<div id="fp-body" style="flex:1;overflow:auto;padding:16px 20px;font-size:13px"><div class="preview-loading">解析中…</div></div></div>';
    document.body.appendChild(ov);
    ov.querySelector("#fp-close").addEventListener("click", function () { ov.remove(); });
    ov.addEventListener("click", function (e) { if (e.target === ov) ov.remove(); });

    var previewCache = {};
    // 「AI 整理后」看的是处理过的图（补白 1:1 / 放大 / 转 jpg），不是原图
    var aiMode = mode === "ai";
    var aiImgUrl = "/api/attachment/normalized/" + encodeURIComponent(msgid) + "/" + idx;
    // 「返回包内清单」统一用事件委托：之前只在表格分支单独绑过，
    // PDF/图片/嵌套包清单这些分支点了没反应（用户报「点不动」）。
    var fpCtx = { msgid: "", idx: 0 };
    // 面包屑：多层级嵌套压缩包时，返回要回「上一级」而不是直接回顶层
    var fpStack = [];
    ov.addEventListener("click", function (e) {
      var el = e.target;
      if (el && el.id === "fp-back") {
        e.preventDefault();
        e.stopPropagation();
        fpStack.pop();                       // 弹掉当前这一层
        var prev = fpStack.length ? fpStack[fpStack.length - 1] : "";
        renderPreview(fpCtx.msgid, fpCtx.idx, prev);
      }
    });

    function renderPreview(msgid, idx, entry) {
      fpCtx.msgid = msgid;
      fpCtx.idx = idx;
      // 记录层级：进入新的 entry 就压栈，返回时弹栈
      if (entry && fpStack[fpStack.length - 1] !== entry) {
        fpStack.push(entry);
      } else if (!entry) {
        fpStack = [];
      }
      var box = ov.querySelector("#fp-body");
      var cacheKey = msgid + "/" + idx + "/" + (entry || "");
      var qs = entry ? "?entry=" + encodeURIComponent(entry) : "";
      var isImgEntry = /\.(jpg|jpeg|png|gif|webp)$/i.test(entry || "");
      // 点击立即给反馈：加载态 / 图片直接流式显示
      if (isImgEntry) {
        box.innerHTML = '<div style="text-align:center"><img src="/api/attachment/raw/' + encodeURIComponent(msgid) + '/' + idx + '?entry=' + encodeURIComponent(entry) + '" style="max-width:100%;max-height:70vh" alt="加载中…" onload="this.style.opacity=1" style2=""><div class="muted" style="margin-top:8px">图片加载中…</div></div>';
      } else {
        box.innerHTML = '<div class="preview-loading">解析中，大文件需要几秒…</div>';
      }
      if (previewCache[cacheKey]) {
        renderCached(box, previewCache[cacheKey], msgid, idx);
        return;
      }
      api("/api/attachment/preview/" + encodeURIComponent(msgid) + "/" + idx + qs).then(function (res) {
        previewCache[cacheKey] = res.body;
        renderCached(box, res.body, msgid, idx);
      }).catch(function (e) {
        ov.querySelector("#fp-body").innerHTML = '<div style="color:#b91c1c">加载失败：' + esc(e.message || "网络错误") + "</div>";
      });
    }
    function renderCached(box, b, msgid, idx) {
      var displayName = name || b.name;
      if (!b.ok) {
        var dbg = b.debug ? '<div class="muted" style="margin-top:8px;font-size:11.5px">调试：' + esc(JSON.stringify(b.debug)) + "</div>" : "";
        box.innerHTML = '<div style="color:#b91c1c">' + esc(b.error || "解析失败") + "</div>" + dbg;
        return;
      }
      // 「返回包内清单」只有压缩包内的文件才需要；顶层附件不该出现这个按钮
      // 只要是「压缩包内的东西」（PDF/表格/图片/嵌套包清单）都要能给返回按钮。
      // 之前只认 pdf_entry 和 table，图片和嵌套 zip 清单没有入口 → 出不来返回按钮。
      var inArchive = !!(b.pdf_entry || b.archive_entry || /包内|嵌套压缩包/.test(String(b.note || "")));
      var back = inArchive
        ? '<div style="margin-bottom:10px"><button class="btn small" id="fp-back">← 返回包内清单</button></div>'
        : "";
      var head = '<div class="muted" style="margin-bottom:10px">' + esc(displayName || b.name) +
        (b.note ? " · " + esc(b.note) : "") + "</div>";
      if (b.kind === "table" && (b.rows || []).length) {
        var thead = "<tr>" + (b.rows[0] || []).map(function (c) { return "<th>" + esc(c) + "</th>"; }).join("") + "</tr>";
        var tbody = b.rows.slice(1, 2000).map(function (r) {
          return "<tr>" + r.map(function (c) { return "<td>" + esc(c) + "</td>"; }).join("") + "</tr>";
        }).join("");
        box.innerHTML = back + head + '<table class="fp-table">' + thead + tbody + "</table>";
      } else if (b.kind === "pdf") {
        var page = 1, pages = b.pages || 1;
        var pdfEntry = b.pdf_entry || "";
        function showPdf() {
          var rawUrl = "/api/attachment/raw/" + encodeURIComponent(msgid) + "/" + idx + "?entry=" + encodeURIComponent(pdfEntry) + "&page=" + page;
          box.innerHTML = back + head +
            '<div style="text-align:center;min-height:200px">' +
            '<div id="pdf-loading" class="muted" style="padding:20px">正在渲染第 ' + page + ' 页…</div>' +
            '<img id="pdf-img" src="' + rawUrl + '" style="display:none;max-width:100%;max-height:66vh;border:1px solid #e2e8f0;border-radius:6px" alt="第 ' + page + ' 页"></div>' +
            '<div style="display:flex;justify-content:center;align-items:center;gap:14px;margin-top:10px">' +
            '<button class="btn small" id="pdf-prev" ' + (page <= 1 ? "disabled" : "") + '>◀ 上一页</button>' +
            '<span style="font-size:13px">第 <b>' + page + "</b> / " + pages + ' 页</span>' +
            '<button class="btn small" id="pdf-next" ' + (page >= pages ? "disabled" : "") + '>下一页 ▶</button></div>' +
            '<div class="muted" style="text-align:center;margin-top:6px;font-size:12px">PDF 渲染查看 · 双击图片可放大</div>';
          box.querySelector("#pdf-prev").addEventListener("click", function () { if (page > 1) { page--; showPdf(); } });
          box.querySelector("#pdf-next").addEventListener("click", function () { if (page < pages) { page++; showPdf(); } });
          var pimg = box.querySelector("#pdf-img");
          var pload = box.querySelector("#pdf-loading");
          pimg.addEventListener("load", function () {
            pimg.style.display = "block";
            if (pload) pload.style.display = "none";
          });
          pimg.addEventListener("error", function () {
            if (pload) {
              pload.textContent = "第 " + page + " 页渲染失败，可能这一页是空白页或文件损坏";
              pload.style.color = "#b91c1c";
            }
          });
          pimg.addEventListener("dblclick", function () { openLightbox(pimg.src); });
        }
        showPdf();
      } else if (b.kind === "zip" && (b.entries || []).length) {
        var rows = b.entries.map(function (e2) {
          var clickable = /\.(xlsx|xls|png|jpg|jpeg|gif|webp|zip|pdf)$/i.test(e2.name);
          var nameCell = clickable
            ? '<td><a href="javascript:void(0)" data-entry="' + esc(e2.entry_path || e2.name) + '" style="color:#2563eb;text-decoration:underline">' + esc(e2.name) + "</a></td>"
            : "<td>" + esc(e2.name) + "</td>";
          return "<tr>" + nameCell + '<td style="text-align:right;color:#64748b">' +
            (e2.size > 1048576 ? (e2.size/1048576).toFixed(1)+" MB" : (e2.size/1024).toFixed(1)+" KB") + "</td></tr>";
        }).join("");
        box.innerHTML = back + head + '<table class="fp-table"><tr><th>包内文件（蓝色可点击预览）</th><th style="text-align:right">大小</th></tr>' + rows + "</table>";
        box.querySelectorAll("[data-entry]").forEach(function (a) {
          a.addEventListener("click", function () { renderPreview(msgid, idx, a.dataset.entry); });
        });
      } else if (b.kind === "text") {
        box.innerHTML = back + head +
          '<pre style="white-space:pre-wrap;word-break:break-word;background:#f8fafc;border:1px solid #eef1f5;' +
          'border-radius:8px;padding:14px 16px;font-size:12.5px;line-height:1.85;max-height:66vh;overflow:auto;margin:0">' +
          esc(b.text || "（无内容）") + "</pre>";
      } else if (b.kind === "unsupported") {
        box.innerHTML = back + head +
          '<div style="text-align:center;padding:40px 20px"><div style="font-size:34px">📦</div>' +
          '<div style="margin-top:12px">' + esc(b.note || "该格式暂不支持在线预览") + "</div>" +
          '<div class="muted" style="margin-top:8px;font-size:12px">可以从这里下载原文件后用本地软件打开</div></div>';
      } else if (b.kind === "image") {
        // 包内图片后端返回的是 base64（data_uri），顶层图片返回的是 raw_url。
        // 之前只取 raw_url，包内图片 src 为空 → 破图。
        var imgSrc = b.raw_url || b.data_uri || "";
        if (aiMode) {
          // AI 整理后：走规格化接口，显示补白/放大/转码后的成品
          var q = "";
          var entRaw = (b.raw_url || "").split("?entry=")[1];
          if (entRaw) q = "?entry=" + entRaw;
          imgSrc = aiImgUrl + q;
        }
        box.innerHTML = back + head +
          '<div style="text-align:center"><img id="img-preview" src="' + esc(imgSrc) +
          '" style="max-width:100%;max-height:70vh;border-radius:8px;box-shadow:0 4px 18px rgba(0,0,0,.12)" alt="图片">' +
          '<div id="img-error-tip" style="display:none;color:#b91c1c;font-size:12.5px;margin-top:10px"></div>' +
          '<div class="muted" style="margin-top:8px">双击图片可全屏查看</div></div>';
        var im = box.querySelector("#img-preview");
        if (im) {
          im.addEventListener("dblclick", function () { openLightbox(im.src); });
          // 文件其实不是有效图片（比如 Mac 压缩包里的 ._ 资源文件）时给明确提示，不要只留破图
          im.addEventListener("error", function () {
            im.style.display = "none";
            var tip = box.querySelector("#img-error-tip");
            if (tip) {
              tip.style.display = "block";
              tip.textContent = "这个文件打不开，可能不是有效图片（Mac 压缩常带 ._ 开头的资源文件，或文件已损坏）";
            }
          });
        }
      } else {
        box.innerHTML = head + '<div class="muted">该格式暂不支持在线预览（图片/PDF/Excel/压缩包可看）。</div>';
      }
    }
    renderPreview(msgid, idx, "");
  }

  function pageChanges() {
    api("/api/changes").then(function (res) {
      var items = (res.body && res.body.items) || [];
      var isAdmin = state.user.role === "admin";
      if (!items.length) {
        $("main").innerHTML = pageHead(isAdmin ? "改动记录" : "我的改动", "谁提的反馈让系统改了什么，都在这里") +
          emptyBox("🗂", "还没有改动记录");
        return;
      }
      var rows = items.map(function (c) {
        var account = c.account || c.username || "未记录账号";
        var who = (c.display_name || "未命名") + "（" + account + "）";
        return "<tr><td style='white-space:nowrap'>" + esc(c.created_at) + "</td>" +
          "<td><b>" + esc(who) + "</b></td>" +
          "<td>" + esc(c.target || c.kind) + "</td><td>" + esc(c.field) + "</td>" +
          "<td><span class='tag'>" + esc(c.old_value) + "</span> → <span class='tag ok'>" + esc(c.new_value) + "</span></td>" +
          "<td class='muted'>" + esc(c.path) + "</td></tr>";
      }).join("");
      $("main").innerHTML = pageHead(isAdmin ? "改动记录" : "我的改动", "共 " + items.length + " 条；每条均显示操作姓名和登录账号") +
        '<div class="card"><div class="table-wrap"><table class="table"><thead><tr>' +
        "<th>时间</th><th>操作账号</th><th>改了什么</th><th>字段</th><th>变化</th><th>路径</th></tr></thead><tbody>" + rows +
        "</tbody></table></div></div>";
    });
  }

  function pageSuggestions() {
    var isAdmin = state.user.role === "admin";
    api("/api/suggestions").then(function (res) {
      var items = (res.body && res.body.items) || [];
      var pending = items.filter(function (s) { return s.status === "pending"; });

      var form = isAdmin ? "" : (
        '<div class="card"><h3>💡 提一条规则建议</h3>' +
        '<p class="muted" style="margin:0 0 14px">规则改动由管理员决定。写清要改什么、为什么改，批了才生效。</p>' +
        '<label class="field"><span>建议改什么</span><input id="sg-title" placeholder="例如：库存低于 50 的事项先归运营"></label>' +
        '<label class="field"><span>为什么这么改</span><textarea id="sg-detail" style="min-height:76px" placeholder="说明原因和影响范围"></textarea></label>' +
        '<button class="btn primary" id="sg-submit">提交建议</button>' +
        '<div class="msg" id="sg-msg"></div></div>'
      );

      var list = items.length ? items.map(function (s) {
        var badge = s.status === "pending" ? '<span class="tag warn">待决定</span>'
          : s.status === "approved" ? '<span class="tag ok">已批准</span>'
          : '<span class="tag bad">已驳回</span>';
        var actions = (isAdmin && s.status === "pending")
          ? '<div style="margin-top:10px;display:flex;gap:8px">' +
            '<button class="btn small ok" data-sg-ok="' + s.id + '">批准</button>' +
            '<button class="btn small danger" data-sg-no="' + s.id + '">驳回</button></div>'
          : "";
        return '<div class="sg-item"><div class="sg-title">' + esc(s.title) + "</div>" +
          (s.detail ? '<div class="sg-detail">' + esc(s.detail) + "</div>" : "") +
          '<div style="display:flex;gap:7px;flex-wrap:wrap">' + badge +
          '<span class="tag role-' + esc(s.role) + '">' + esc(s.role_label) + "</span>" +
          '<span class="tag">' + esc(s.display_name) + "</span>" +
          '<span class="tag">' + esc(s.created_at) + "</span></div>" + actions + "</div>";
      }).join("") : emptyBox("💡", "还没有规则建议");

      $("main").innerHTML = pageHead("规则建议",
        isAdmin ? "共 " + pending.length + " 条待你决定" : "你提的建议，管理员批了才生效") +
        form + '<div class="card"><h3>建议列表（' + items.length + "）</h3>" + list + "</div>";

      var btn = $("sg-submit");
      if (btn) {
        btn.addEventListener("click", function () {
          var title = ($("sg-title").value || "").trim();
          if (!title) { $("sg-msg").textContent = "请写明建议改什么"; $("sg-msg").className = "msg bad"; return; }
          post("/api/suggestions", { title: title, detail: $("sg-detail").value }).then(function (r) {
            if (r.body && r.body.ok) { toast("已提交，等管理员决定"); pageSuggestions(); }
            else { $("sg-msg").textContent = (r.body && r.body.error) || "提交失败"; $("sg-msg").className = "msg bad"; }
          });
        });
      }

      document.querySelectorAll("[data-sg-ok]").forEach(function (b) {
        b.addEventListener("click", function () {
          post("/api/admin/suggestions/" + b.dataset.sgOk + "/approve", {}).then(function () {
            toast("已批准"); load();
          });
        });
      });
      document.querySelectorAll("[data-sg-no]").forEach(function (b) {
        b.addEventListener("click", function () {
          askNote("驳回这条规则建议？", "驳回理由（可留空）", true).then(function (note) {
            if (note === null) return;
            post("/api/admin/suggestions/" + b.dataset.sgNo + "/reject", { note: note }).then(function () {
              toast("已驳回"); load();
            });
          });
        });
      });
    });
  }

  /* ---------- 管理员 ---------- */

  function pagePending() {
    api("/api/admin/overview").then(function (res) {
      var b = res.body || {};
      var pending = b.pending || [];
      state.pendingCount = pending.length;
      var rows = pending.length ? pending.map(function (u) {
        return "<tr><td><b>" + esc(u.display_name) + "</b></td><td>" + esc(u.username) +
          '</td><td><span class="tag role-' + esc(u.role) + '">' + esc(u.role_label) + "</span></td><td class='muted'>" +
          esc(u.created_at) + '</td><td style="white-space:nowrap">' +
          '<button class="btn small ok" data-approve="' + u.id + '">通过</button> ' +
          '<button class="btn small danger" data-reject-user="' + u.id + '">拒绝</button></td></tr>';
      }).join("") : '<tr><td colspan="5" class="muted" style="padding:24px;text-align:center">没有待审批的申请</td></tr>';

      $("main").innerHTML = pageHead("注册审批", "有人注册后在这里批准，批准后对方就能登录") +
        '<div class="card"><div class="table-wrap"><table class="table"><thead><tr>' +
        "<th>姓名</th><th>账号</th><th>岗位</th><th>申请时间</th><th>操作</th></tr></thead><tbody>" +
        rows + "</tbody></table></div></div>";

      document.querySelectorAll("[data-approve]").forEach(function (b) {
        b.addEventListener("click", function () {
          post("/api/admin/users/" + b.dataset.approve + "/approve", {}).then(function () {
            toast("已通过，对方可以登录了"); load();
          });
        });
      });
      document.querySelectorAll("[data-reject-user]").forEach(function (b) {
        b.addEventListener("click", function () {
          post("/api/admin/users/" + b.dataset.rejectUser + "/reject", {}).then(function () {
            toast("已拒绝"); load();
          });
        });
      });
    });
  }

  function pageAllFeedback() {
    api("/api/feedback").then(function (res) {
      var items = (res.body && res.body.items) || [];
      if (!items.length) {
        $("main").innerHTML = pageHead("全部反馈", "") + emptyBox("💬", "还没有人提交反馈");
        return;
      }
      var rows = items.map(function (f) {
        return "<tr><td style='white-space:nowrap'>" + esc(f.created_at) + "</td><td>" + esc(f.display_name) +
          '</td><td><span class="tag role-' + esc(f.role) + '">' + esc(f.role) + "</span></td><td>" +
          esc(f.question) + "</td><td class='muted'>" + esc(String(f.answer || "").slice(0, 70)) + "</td></tr>";
      }).join("");
      $("main").innerHTML = pageHead("全部反馈", "共 " + items.length + " 条") +
        '<div class="card"><div class="table-wrap"><table class="table"><thead><tr>' +
        "<th>时间</th><th>谁</th><th>岗位</th><th>问了什么</th><th>回答摘要</th></tr></thead><tbody>" +
        rows + "</tbody></table></div></div>";
    });
  }

  function pageUsers() {
    api("/api/admin/overview").then(function (res) {
      var users = (res.body && res.body.users) || [];
      var rows = users.length ? users.map(function (u) {
        var st = u.status === "active" ? '<span class="tag ok">已批准</span>'
          : u.status === "pending" ? '<span class="tag warn">待批</span>'
          : '<span class="tag bad">已拒绝</span>';
        return "<tr><td><b>" + esc(u.display_name) + "</b></td><td>" + esc(u.username) +
          '</td><td><span class="tag role-' + esc(u.role) + '">' + esc(u.role_label) + "</span></td><td>" + st +
          "</td><td class='muted'>" + esc(u.last_login || "从未登录") + "</td></tr>";
      }).join("") : '<tr><td colspan="5" class="muted" style="padding:24px;text-align:center">还没有注册用户</td></tr>';

      $("main").innerHTML = pageHead("人员管理", "共 " + users.length + " 人") +
        '<div class="card"><div class="table-wrap"><table class="table"><thead><tr>' +
        "<th>姓名</th><th>账号</th><th>岗位</th><th>状态</th><th>最后登录</th></tr></thead><tbody>" +
        rows + "</tbody></table></div></div>";
    });
  }

  /* ---------- 调度 ---------- */

  async function pageZeroStock() {
    var main = $("main");
    main.innerHTML = pageHead("补货确认", "同一批次只要有 SKU 库存为零，整批暂停。请运营核对下列零库存 SKU：全部有补货计划才放行；任一项无计划，数据组停止整理整批。") +
      '<div class="filter-select"><label for="stock-query">查找批次或 SKU</label>' +
      '<input type="search" id="stock-query" placeholder="批次编号或 SKU">' +
      '<label for="stock-filter">状态</label><select id="stock-filter">' +
      '<option value="">全部</option><option value="pending">待确认</option>' +
      '<option value="has_plan">有补货计划</option><option value="no_plan">无补货计划</option></select>' +
      '<button class="btn small" id="stock-refresh">刷新</button></div>' +
      '<div id="stock-results" aria-live="polite">正在读取批次…</div>';
    var results = $("stock-results");
    var query = $("stock-query"), filter = $("stock-filter");
    query.value = state.stockQuery || "";
    filter.value = state.stockFilter || "";
    $("stock-refresh").onclick = pageZeroStock;
    var rows = [];
    function draw() {
      var term = query.value.trim().toLowerCase();
      state.stockQuery = query.value;
      state.stockFilter = filter.value;
      var visible = rows.filter(function (row) {
        return (!filter.value || row.decision === filter.value) &&
          [row.batch_id].concat(row.skus || []).some(function (v) { return String(v).toLowerCase().includes(term); });
      });
      if (!visible.length) {
        results.innerHTML = emptyBox("📦", rows.length ? "没有符合条件的批次。" : "还没有识别到零库存批次。");
        return;
      }
      var labels = {pending: "待运营确认", has_plan: "有补货计划，可继续整理", no_plan: "无补货计划，数据组停止整理"};
      results.innerHTML = visible.map(function (row) {
        var skus = (row.skus || []).map(esc).join("、");
        var details = row.decision === "pending" ? "" : '<p>确认人：' + esc(row.decided_by) +
          '　时间：' + esc(row.decided_at) + '</p>' + (row.note ? '<p>说明：' + esc(row.note) + '</p>' : "");
        var history = row.history || [];
        if (history.length) {
          details += '<details><summary>确认记录（' + history.length + '）</summary><ul>' +
            history.map(function (entry) {
              return '<li>' + esc(entry.decided_at) + ' · ' + esc(entry.decided_by) + ' · ' +
                esc(labels[entry.decision] || entry.decision) + '<br>当时的零库存 SKU：' +
                esc((entry.skus || []).join("、")) + (entry.note ? '<br>说明：' + esc(entry.note) : "") + '</li>';
            }).join("") + '</ul></details>';
        }
        var actions = row.decision === "pending" && state.user.role === "operations" ?
          '<div class="t-actions"><button class="btn primary small" data-stock-decision="has_plan">全部有补货计划，放行整批</button>' +
          '<button class="btn small" data-stock-decision="no_plan">有 SKU 无补货计划，停止整批</button></div>' : "";
        return '<article class="todo" data-stock-batch="' + esc(row.batch_id) + '"><h3>' + esc(row.batch_id) +
          '</h3><p>零库存 SKU：' + (skus || "未提供") + '</p><div class="tag">' + esc(labels[row.decision] || row.decision) +
          '</div>' + details + actions + '</article>';
      }).join("");
    }
    query.oninput = filter.onchange = draw;
    results.onclick = async function (event) {
      var button = event.target.closest("[data-stock-decision]");
      if (!button) return;
      var card = button.closest("[data-stock-batch]");
      var batch = card.dataset.stockBatch, decision = button.dataset.stockDecision;
      var snapshot = rows.find(function (row) { return row.batch_id === batch; });
      if (!snapshot) return;
      var claim = decision === "no_plan" ? "有零库存 SKU 无补货计划，数据组将停止整理整批" : "列出的全部零库存 SKU 均有补货计划，整批可继续整理";
      var note = await askNote("确认批次 " + batch + "：" + claim + "？", "可填写运营依据，限 500 字", true);
      if (note === null) return;
      if (note.length > 500) { toast("说明最多 500 字", true); return; }
      card.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
      try {
        var res = await post("/api/operations/zero-stock", {
          batch_id: batch, decision: decision, note: note, expected_skus: snapshot.skus
        });
        toast(res.body.ok ? "补货决定已记录" : (res.body.error || "提交失败"), !res.body.ok);
      } catch (err) {
        toast("连接中断，请刷新核对决定是否已保存", true);
      } finally {
        if (state.page === "zero-stock") pageZeroStock();
      }
    };
    try {
      var res = await api("/api/operations/zero-stock");
      if (!res.body.ok) throw new Error(res.body.error || "读取失败");
      rows = res.body.items || [];
      draw();
    } catch (err) {
      results.textContent = err.message || "读取失败，请刷新重试";
    }
  }

  function render() {
    renderNav();
    var map = {
      workflow: pageWorkflow,
      "zero-stock": pageZeroStock,
      groups: pageGroups,
      archived: pageArchived, messages: pageMessages,
      changes: pageChanges, allchanges: pageChanges, suggestions: pageSuggestions,
      pending: pagePending, alltodos: pageAllTodos,
      allfeedback: pageAllFeedback, users: pageUsers
    };
    (map[state.page] || pageWorkflow)();
    window.scrollTo(0, 0);
    scheduleAutoRefresh();
  }

  // ---------- 自动刷新 ----------
  // 数据组不用按 F5：待办页、群页每 5 秒自己更新一次。
  // 规则：弹窗打开时不刷新（避免打断输入）、标签页不可见时不刷新（省请求）。
  var autoTimer = null;
  var AUTO_PAGES = { workflow: 1, groups: 1, group: 1, messages: 1 };

  function hasOverlay() {
    return !!document.querySelector("dialog[open], .batch-overlay") || Array.prototype.some.call(document.body.children, function (el) {
      return el.style.position === "fixed" && Number(el.style.zIndex) >= 50;
    }) || !!document.querySelector('div[style*="z-index:1000"], div[style*="z-index:60"], div[style*="z-index:50"]');
  }

  // 数据签名：内容没变就不重绘。每 5 秒整页重建会让人看着页面一直闪。
  var autoSig = {};

  function softRefresh() {
    var isGroup = !!state.currentRoomid;
    // 批次工作流页：**只在数据真变时重绘**，不做 3 秒整页重建——
    // 整页重建会打断下拉选择、收起展开的清单、丢失焦点（用户要求数据更新不影响操作）。
    // 签名包含：待办（id/状态/标题）+ 批次（id/状态/待办数），新批次、状态变化都能触发。
    if (!isGroup && state.page === "workflow") {
      if (document.hidden || hasOverlay() || userIsBusy()) return;
      Promise.all([
        api("/api/todos?status=open&include_summaries=0"),
        api("/api/batches").catch(function () { return { body: { batches: [] } }; })
      ]).then(function (all) {
        if (state.page !== "workflow") return;
        var items = (all[0] && all[0].body && all[0].body.items) || [];
        var bs = (all[1] && all[1].body && all[1].body.batches) || [];
        var sig = items.map(function (x) {
          return [x.id, x.status, String(x.title || "").slice(0, 24), x.note ? 1 : 0].join("~");
        }).join(";") + "||" + bs.map(function (b) {
          return [b.batch_id, b.status || "", b.open_count || 0, b.distribution || ""].join("~");
        }).join(";") + "||" + String((all[0].body || {}).archive_seq || (all[1].body || {}).archive_seq || "");
        if (state.wfSig === sig) return;   // 一模一样：页面纹丝不动
        state.wfSig = sig;
        var wy = window.scrollY || document.documentElement.scrollTop || 0;
        pageWorkflow();
        window.scrollTo(0, wy);
      }).catch(function () { /* 网络抖动忽略，下轮再比 */ });
      return;
    }
    var key = isGroup ? "g:" + state.currentRoomid : "p:" + state.page;
    // 消息页看的是聊天流水，签名要用消息列表；其它页看待办列表
    var url = isGroup
      ? "/api/group/" + encodeURIComponent(state.currentRoomid)
      : state.page === "messages"
        // 必须带上当前筛选条件，否则自动刷新会把用户筛掉的群/私聊又刷回来
        ? "/api/messages?limit=200&scope=" + encodeURIComponent(state.msgScope || "group")
          + (state.msgTarget
              ? ((state.msgScope === "direct" ? "&user=" : "&roomid=") + encodeURIComponent(state.msgTarget))
              : "")
        : state.page === "groups"
          // 群列表本身也会变化（新群加入、群名/供应商标签更新），不能只看待办列表。
          ? "/api/groups"
          : "/api/todos?status=open&include_summaries=0";

    api(url).then(function (res) {
      var items = isGroup
        ? ((res.body && res.body.todos) || [])
        : state.page === "groups"
          ? ((res.body && res.body.groups) || [])
          : state.page === "messages"
            ? ((res.body && res.body.items) || [])
            : ((res.body && res.body.items) || []);
      var sig = items.map(function (t) {
        if (state.page === "groups" && !isGroup) {
          return [t.roomid || "", t.display_name || "", t.supplier_code || "", t.open_count || 0].join("|");
        }
        // note（草稿）也要进签名：草稿是后生成的，不比较它页面就看不到新的话术。
        return [t.id || t.msgid, t.status || t.msgtype, t.role || "",
                t.title || "", t.note || "", t.detail || ""].join("|");
      }).join(";");
      // 「复制全部追问」按批次跨岗位全量生成，可能因为**其它岗位**待办关闭而变化，
      // 而当前账号可见的 items 一个字段都没动（2026-11-06 跨角色修复后）。
      // 只比 items 会让页面不重绘，用户复制到旧话术。汇总话术必须单独进签名。
      if (!isGroup && (res.body && res.body.summaries)) {
        var sums = res.body.summaries;
        sig += "||" + Object.keys(sums).sort().map(function (k) {
          return k + "=" + String(sums[k] || "");
        }).join(";");
      }
      // 内容一模一样：什么都不做，页面纹丝不动
      if (autoSig[key] === sig) return;
      autoSig[key] = sig;

      var top = window.scrollY || document.documentElement.scrollTop || 0;
      if (isGroup) {
        pageGroupDetail(state.currentRoomid);
      } else {
        var map = {
          workflow: pageWorkflow,
          groups: pageGroups, archived: pageArchived, messages: pageMessages,
          changes: pageChanges, allchanges: pageChanges, suggestions: pageSuggestions,
          pending: pagePending, alltodos: pageAllTodos,
          allfeedback: pageAllFeedback, users: pageUsers,
        };
        var fn = map[state.page];
        if (fn) fn();
      }
      // 重绘后把滚动位置还原，避免"页面跳回顶部"
      requestAnimationFrame(function () { window.scrollTo(0, top); });
    }).catch(function () {});
  }

  // 用户正在选文字或输入时不要重绘——重绘会把选区清掉、把输入框清空，
  // 表现就是「页面一直在抖/字打一半没了」。
  function userIsBusy() {
    var sel = window.getSelection && window.getSelection();
    if (sel && String(sel).length > 0) return true;
    var el = document.activeElement;
    if (el && /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) return true;
    return false;
  }

  function scheduleAutoRefresh() {
    if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
    var pageKey = state.page === "group" ? "group" : state.page;
    if (!AUTO_PAGES[pageKey] && !state.currentRoomid) return;
    autoTimer = setInterval(function () {
      if (document.hidden) return;
      if (hasOverlay()) return;
      if (userIsBusy()) return;
      softRefresh();
    }, 3000);
  }

  // ---------- 前端代码自动更新 ----------
  // 服务端发版后，已打开的页面 10 秒内自动整页重载，不再需要人工 Ctrl+F5。
  // 版本是 login.html / app.html / team.js / team.css 的内容指纹，内容没变就不动。
  // 首轮只记基线，避免刚打开页面就重载一次。
  var clientVersion = "";

  function checkClientVersion() {
    api("/api/client_version").then(function (res) {
      var v = res && res.body && res.body.version;
      if (!v) return;
      if (!clientVersion) { clientVersion = v; return; }
      if (v !== clientVersion) {
        // 先对齐基线再重载：重载若被浏览器延迟/节流，下一轮不会重复触发重载风暴。
        clientVersion = v;
        location.reload();
      }
    }).catch(function () { /* 网络抖动忽略，下轮再查 */ });
  }

  // 独立于 5 秒数据轮询：任何页面都检测；弹窗打开、正在选字或输入时不打断操作。
  checkClientVersion();
  setInterval(function () {
    if (document.hidden || hasOverlay() || userIsBusy()) return;
    checkClientVersion();
  }, 10000);

  function load() {
    return api("/api/todos?status=open&include_summaries=0").then(function (res) {
      var c = (res.body && res.body.counts) || {};
      state.counts = {};
      Object.keys(c).forEach(function (k) { state.counts[k] = (c[k] && c[k].open) || 0; });
      return api("/api/suggestions?status=pending").catch(function () { return null; });
    }).then(function (sg) {
      state.suggestCount = ((sg && sg.body && sg.body.items) || []).length;
      return api("/api/admin/overview").catch(function () { return null; });
    }).then(function (adm) {
      if (state.user.role === "admin" && adm && adm.body && adm.body.ok) {
        state.pendingCount = (adm.body.pending || []).length;
      }
      render();
    });
  }

  function boot() {
    api("/api/me").then(function (res) {
      if (!res.body || !res.body.logged_in) { location.href = "/"; return; }
      state.user = res.body.user;
      state.page = "workflow";
      renderWho();
      load();
    }).catch(function () { location.href = "/"; });
  }

  $("logout-btn").addEventListener("click", function () {
    post("/api/logout", {}).then(function () { location.href = "/"; });
  });

  boot();
})();


