/* Reusable AI Assist component controller.
 *
 * One shared template (templates/_ai_assist.html) + this controller serve
 * every AI-assisted feature: prompt box, stop-capable run button, staged
 * crafting feedback, a chronological question/answer thread, and a result
 * card shell. A feature only supplies its endpoint, stage copy, and result
 * rendering — the markup and interaction model never fork.
 *
 *   initAIAssist({
 *     prefix:       'nl',                       // id prefix used by the macro
 *     endpoint:     '/api/strategies/generate',
 *     minLength:    10,                         // prompt validation
 *     tooShortMsg:  'Describe the strategy …',  // prompt validation copy
 *     stages:       ['Reading …', …],           // rotating crafting feedback
 *     renderResult(res) { … },                  // feature card (non-clarify)
 *   }); *
 * Response contract: {status:'clarify', question} opens a thread round
 * (handled here); every other payload is passed to renderResult verbatim.
 * Depends on the globals postJson(url, body, {signal}) and showToast().
 */

const AI_ICON_STOP = '<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor"><rect x="2.5" y="2.5" width="11" height="11" rx="2"/></svg>';
const AI_STAGE_PERIOD_MS = 8000;

function initAIAssist(cfg) {
  const el = (sfx) => document.getElementById(cfg.prefix + '-' + sfx);
  const box = el('box');
  if (!box) return;
  const btn = el('run');
  const btnIcon = btn.querySelector('.ai-assist-run-icon');
  const btnLabel = btn.querySelector('.ai-assist-run-label');
  const textarea = el('text');
  const progress = el('progress');
  const statusEl = el('progress-status');
  const timerEl = el('progress-timer');
  const thread = el('thread');
  const answerRow = el('answer-row');
  const answerInput = el('answer');
  const answerSend = el('answer-send');
  const resultCard = el('result');
  const actionsRow = box.querySelector('.ai-assist-actions');
  const stages = (Array.isArray(cfg.stages) && cfg.stages.length) ? cfg.stages : ['Working on it…'];

  let abort = null;          // AbortController of the in-flight run
  let timerInterval = null;  // elapsed-seconds ticker
  let stageInterval = null;  // rotating stage-message ticker
  let pendingUserMsg = null; // user bubble of the run in flight (abort rollback)
  const idleRunLabel = btnLabel.textContent; // from the template — single source

  // While a run is active the button is a Stop control; otherwise it starts one.
  btn.addEventListener('click', () => {
    if (abort) { abort.abort(); return; }
    run(false);
  });
  answerSend.addEventListener('click', () => run(true));
  answerInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); run(true); }
  });

  function placeProgress(afterAnswer) {
    // Chronological placement: below the run button for a fresh prompt,
    // below the user's answer while a follow-up is being processed.
    (afterAnswer ? answerRow : actionsRow).after(progress);
  }

  function setRunning(running) {
    if (running) {
      btn.classList.add('is-running');
      btn.setAttribute('aria-label', 'Stop generation');
      btnIcon.innerHTML = AI_ICON_STOP;
      btnLabel.textContent = 'Stop';
      progress.hidden = false;
      // Inputs lock mid-flight: the payload already left, and edits made
      // now would silently desync from whatever comes back.
      textarea.disabled = true;
      answerInput.disabled = true;
      answerSend.disabled = true;
      startFeedback();
    } else {
      btn.classList.remove('is-running');
      btn.removeAttribute('aria-label');
      btnIcon.innerHTML = '';
      btnLabel.textContent = idleRunLabel;
      progress.hidden = true;
      textarea.disabled = false;
      answerInput.disabled = false;
      answerSend.disabled = false;
      stopFeedback();
    }
  }

  function startFeedback() {
    const startedAt = Date.now();
    let stageIdx = 0;
    statusEl.textContent = stages[0];
    timerEl.textContent = '0s';
    timerInterval = setInterval(() => {
      const secs = Math.floor((Date.now() - startedAt) / 1000);
      timerEl.textContent = secs < 60
        ? `${secs}s`
        : `${Math.floor(secs / 60)}m ${String(secs % 60).padStart(2, '0')}s`;
    }, 1000);
    stageInterval = setInterval(() => {
      stageIdx = (stageIdx + 1) % stages.length;
      statusEl.classList.remove('stage-swap');
      void statusEl.offsetWidth; // restart the fade-in animation
      statusEl.textContent = stages[stageIdx];
      statusEl.classList.add('stage-swap');
    }, AI_STAGE_PERIOD_MS);
  }

  function stopFeedback() {
    clearInterval(timerInterval);
    timerInterval = null;
    clearInterval(stageInterval);
    stageInterval = null;
  }

  function appendThreadMsg(kind, text) {
    thread.hidden = false;
    const msg = document.createElement('div');
    msg.className = 'ai-msg ' + kind;
    const avatar = document.createElement('span');
    avatar.className = 'ai-msg-avatar';
    avatar.textContent = kind === 'ai' ? 'AI' : 'You';
    const p = document.createElement('p');
    p.textContent = text;
    msg.appendChild(avatar);
    msg.appendChild(p);
    thread.appendChild(msg);
    return msg;
  }

  function hideThreadIfEmpty() {
    if (!thread.children.length) thread.hidden = true;
  }

  async function run(useAnswer) {
    if (abort) return; // one run in flight at a time
    const text = textarea.value.trim();
    if (text.length < (cfg.minLength || 1)) {
      showToast(cfg.tooShortMsg || 'Please provide a longer description.', 'error');
      return;
    }
    const body = { text };
    // Optional hook: features can add fields (e.g. chat history) without
    // forking the controller. Default single-shot behavior is unchanged.
    if (typeof cfg.decorateBody === 'function') cfg.decorateBody(body);
    if (useAnswer) {
      const answer = answerInput.value.trim();
      if (!answer) {
        showToast('Type an answer first.', 'error');
        return;
      }
      body.answer = answer;
    } else if (cfg.multiTurn) {
      // Multi-turn chat: the thread persists across prompts; each new
      // question is appended as its own user bubble.
      appendThreadMsg('user', text);
      answerRow.hidden = true;
    } else {
      // A fresh prompt starts a new conversation: drop the old thread,
      // the pending question, and any stale result card.
      thread.innerHTML = '';
      thread.hidden = true;
      answerRow.hidden = true;
    }
    // A stale result must not sit next to a new run.
    resultCard.hidden = true;
    resultCard.innerHTML = '';

    if (useAnswer) {
      // The send UI goes away as soon as the answer is sent; the bubble
      // below the question is the user's copy of what was sent.
      pendingUserMsg = appendThreadMsg('user', body.answer);
      answerRow.hidden = true;
    }
    placeProgress(useAnswer);

    abort = new AbortController();
    setRunning(true);
    try {
      const res = await postJson(cfg.endpoint, body, { signal: abort.signal });
      if (res && res.status === 'clarify' && res.question) {
        appendThreadMsg('ai', res.question);
        answerInput.value = '';
        answerRow.hidden = false;
        // Focus after the finally-block re-enables the input.
        setTimeout(() => answerInput.focus(), 0);
      } else {
        cfg.renderResult(res);
      }
    } catch (error) {
      if (error && error.name === 'AbortError') {
        showToast('Generation stopped.', 'info');
        if (pendingUserMsg) {
          // Roll the unsent exchange back into the input so it can be edited.
          pendingUserMsg.remove();
          hideThreadIfEmpty();
          answerInput.value = body.answer || '';
          answerRow.hidden = false;
        }
      } else {
        showToast(error.message, 'error');
      }
    } finally {
      pendingUserMsg = null;
      abort = null;
      setRunning(false);
    }
  }
}
