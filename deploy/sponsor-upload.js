const logoForm = document.querySelector('#logo-upload, #participant-draft');
if (logoForm) {
  const input = logoForm.elements.logo;
  const feedback = logoForm.querySelector('[role="alert"]');
  const button = logoForm.querySelector('button');
  const zh = document.documentElement.lang === 'zh';
  let label = button.textContent;
  const t = (chinese, english) => zh ? chinese : english;
  const checkout = document.querySelector('#participant-checkout');
  let paid = !checkout;
  let checking = false;
  let timer;
  let attempts = 0;

  async function checkPayment() {
    if (checking || paid) return;
    checking = true;
    const status = logoForm.querySelector('[role="status"]');
    try {
      const result = await fetch('/auth/zhihu/sponsors/subscription-status', {
        method: 'POST', body: new URLSearchParams({csrf: logoForm.elements.csrf.value}),
        signal: AbortSignal.timeout(10000),
      });
      if (!result.ok) throw new Error();
      if ((await result.json()).active === true) {
        paid = true;
        clearInterval(timer);
        logoForm.querySelector('[data-refresh]').hidden = true;
        logoForm.querySelector('[data-sync-hint]')?.setAttribute('hidden', '');
        status.textContent = t('捐助已确认，请核对资料并提交审核。', 'Donation confirmed. Check your details and submit for review.');
        label = t('提交审核', 'Submit for review');
        button.textContent = label;
      } else {
        status.textContent = t('暂未确认到账。若已捐助，请等约 5 分钟再查。同步有时会更久，若一直未确认，请在爱发电私信创作者核对订单。', 'Payment is pending. If you already donated, check again in about 5 minutes. Sync can take longer. If it remains pending, message the creator on Afdian to check your order.');
      }
    } catch {
      status.textContent = t('暂时无法确认，请稍后刷新捐助状态。', 'Unable to confirm. Check the donation status again later.');
    } finally {
      checking = false;
    }
  }
  if (checkout) {
    button.disabled = false;
    logoForm.querySelector('[data-refresh]').addEventListener('click', checkPayment);
    window.addEventListener('focus', checkPayment);
  }

  function showError(message, signIn = false) {
    feedback.textContent = message;
    if (signIn) {
      const link = document.createElement('a');
      link.href = logoForm.dataset.desk || '/auth/zhihu/sponsors?lang=' + (zh ? 'zh' : 'en');
      link.textContent = t('打开登录页', 'Open the sign-in page');
      feedback.append(' ', link);
    }
    feedback.hidden = false;
  }

  function validSize() {
    feedback.hidden = true;
    if (input.files[0]?.size > Number(logoForm.dataset.maxBytes)) {
      showError(t('文件超过 4 MiB，请压缩或换一张图片。', 'The file exceeds 4 MiB. Compress it or choose another image.'));
      return false;
    }
    return true;
  }

  input.addEventListener('change', validSize);
  logoForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (button.disabled || !validSize()) return;
    if (!paid) {
      const name = logoForm.elements.namedItem('name').value.trim();
      if (!name) return showError(t('请填写单位全称。', 'Enter the organization name.'));
      checkout.elements.namedItem('name').value = name;
      checkout.requestSubmit();
      logoForm.querySelector('[role="status"]').textContent = t('请在新页面完成捐助，再回到本页提交审核。', 'Donate in the new tab, then return here to submit for review.');
      clearInterval(timer);
      attempts = 0;
      timer = setInterval(() => {
        if (++attempts >= 24) clearInterval(timer);
        if (!document.hidden) checkPayment();
      }, 30000);
      return;
    }
    button.disabled = true;
    button.textContent = t('正在提交…', 'Submitting…');
    const fallback = t('提交未完成，请检查连接后重试。', 'Submission incomplete. Check your connection and retry.');
    try {
      const result = await fetch(logoForm.action, {
        method: 'POST',
        body: new FormData(logoForm),
        signal: AbortSignal.timeout(30000),
      });
      if (result.ok && result.redirected) {
        location.assign(result.url);
        return;
      }
      const response = new DOMParser().parseFromString(await result.text(), 'text/html');
      showError(response.querySelector('[role="alert"]')?.textContent || fallback, result.status === 403);
    } catch {
      showError(fallback);
    } finally {
      button.disabled = false;
      button.textContent = label;
    }
  });
}

const orderForm = document.querySelector('#sponsor-order');
if (orderForm) {
  const list = document.querySelector('#sponsor-sort-list');
  const save = orderForm.querySelector('button');
  const original = orderForm.elements.original.value;
  let dragged = null;

  function updateOrder() {
    const entries = [...list.children];
    for (const [index, entry] of entries.entries()) {
      entry.querySelector('[data-move="-1"]').setAttribute('aria-disabled', index === 0);
      entry.querySelector('[data-move="1"]').setAttribute('aria-disabled', index === entries.length - 1);
    }
    const order = entries.map(entry => entry.dataset.sponsorId).join(',');
    orderForm.elements.order.value = order;
    save.disabled = order === original;
  }

  list.addEventListener('dragstart', (event) => {
    if (!event.target.matches('.drag-handle')) return;
    dragged = event.target.closest('.submission');
    event.dataTransfer.setData('text/plain', dragged.dataset.sponsorId);
    event.dataTransfer.effectAllowed = 'move';
    dragged.classList.add('dragging');
  });
  list.addEventListener('dragover', (event) => {
    if (!dragged) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
  });
  list.addEventListener('drop', (event) => {
    if (!dragged) return;
    event.preventDefault();
    const target = event.target.closest('.submission');
    if (!target || dragged === target) return;
    if (dragged.compareDocumentPosition(target) & Node.DOCUMENT_POSITION_FOLLOWING) target.after(dragged);
    else target.before(dragged);
    updateOrder();
  });
  list.addEventListener('dragend', () => {
    dragged?.classList.remove('dragging');
    dragged = null;
  });
  list.addEventListener('click', (event) => {
    const move = event.target.closest('[data-move]');
    if (!move || move.getAttribute('aria-disabled') === 'true') return;
    const entry = move.closest('.submission');
    if (move.dataset.move === '-1') entry.previousElementSibling.before(entry);
    else entry.nextElementSibling.after(entry);
    move.focus();
    updateOrder();
  });
  for (const controls of list.querySelectorAll('.sort-controls')) controls.hidden = false;
  orderForm.hidden = false;
  updateOrder();
}
