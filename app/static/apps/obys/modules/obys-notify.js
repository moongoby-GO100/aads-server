/* 사용자의 버튼 동작에서만 권한을 요청한다. */
(() => {
  if (new URLSearchParams(location.search).get('preview') === '1') return;
  const admin = document.currentScript?.dataset.admin === 'true';
  const clockKey = 'obys_clock_business_id';
  const incoming = new URLSearchParams(location.search).get(clockKey);
  // clock.html 자체 코드가 읽기 전에 사업장 전달 규칙을 복원한다.
  if (incoming && incoming.length < 100) localStorage.setItem(clockKey, incoming);
  const ready = () => {
    const panel = document.getElementById('obysNotifications');
    if (!panel) return;
    const button = document.createElement('button');
    button.type = 'button'; button.textContent = '알림 설정'; button.style.minHeight = '44px';
    const content = document.createElement('div'); content.setAttribute('aria-live', 'polite');
    panel.append(button, content);
    const ua = navigator.userAgent;
    const ios = /iPad|iPhone|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
    const version = ua.match(/OS (\d+)_(\d+)/);
    const oldIOS = version && (+version[1] < 16 || (+version[1] === 16 && +version[2] < 4));
    if (/KAKAOTALK/i.test(ua) || (ios && (oldIOS || !(navigator.standalone || matchMedia('(display-mode: standalone)').matches))) ||
        !('PushManager' in window) || !('serviceWorker' in navigator) || !('Notification' in window)) {
      button.hidden = true;
      content.textContent = '알림은 지원 브라우저에서 사용할 수 있습니다. iOS 16.4 이상은 Safari에서 홈 화면에 설치한 뒤 열어주세요. 카카오톡에서는 외부 브라우저로 열어주세요.';
      return;
    }
    const business = () => localStorage.getItem(admin ? 'obys_v41_business_id' : clockKey);
    async function api(path = '', body, method = 'GET', bid = business()) {
      if (!bid) throw Error('사업장을 먼저 선택해주세요.');
      const token = localStorage.getItem('aads_token') || localStorage.getItem('fb_access_token');
      const res = await fetch('/api/v1/obys/' + encodeURIComponent(bid) + '/notifications' + path, {
        method, credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(10000),
        headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {})
      });
      const data = await res.json();
      if (!res.ok) throw Error(typeof data.detail === 'string' ? data.detail : '알림 설정에 실패했습니다.');
      return data;
    }
    const action = (label, fn) => {
      const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.style.minHeight = '44px';
      b.onclick = async () => { b.disabled = true; try { await fn(); } catch (e) { content.append(document.createTextNode(e.message)); } finally { b.disabled = false; } };
      content.append(b);
    };
    button.onclick = async () => {
      button.disabled = true;
      try {
        let bid = business();
        if (!bid) {
          const token = localStorage.getItem('aads_token') || localStorage.getItem('fb_access_token');
          const response = await fetch('/api/v1/workspaces/businesses', { credentials: 'same-origin',
            headers: token ? { Authorization: 'Bearer ' + token } : {}, signal: AbortSignal.timeout(10000) });
          if (!response.ok) throw Error('사업장 목록을 불러오지 못했습니다.');
          const list = (await response.json()).businesses || [];
          if (list.length === 1) { bid = list[0].id; localStorage.setItem(clockKey, bid); }
          else {
            content.replaceChildren(document.createTextNode('사업장을 선택한 뒤 알림 설정을 다시 눌러주세요.'));
            const select = document.createElement('select'); select.setAttribute('aria-label', '알림 사업장');
            select.append(new Option('사업장 선택', ''));
            for (const item of list) select.append(new Option(item.name, item.id));
            select.onchange = () => { if (select.value) localStorage.setItem(clockKey, select.value); };
            content.append(select); return;
          }
        }
        const data = await api('', null, 'GET', bid); content.replaceChildren();
        if (!data.configured) { content.textContent = '알림 키 미설정'; return; }
        const status = document.createElement('p'); status.textContent = data.subscribed ? '이 계정에 등록된 알림 기기가 있습니다.' : '알림 꺼짐'; content.append(status);
        action('알림 허용 · 이 기기 등록', async () => {
          // Permission request stays inside explicit click, before async network work.
          if (await Notification.requestPermission() !== 'granted') throw Error('브라우저 설정에서 알림을 허용해주세요.');
          const registration = await navigator.serviceWorker.register('/static/apps/obys/sw.js');
          await navigator.serviceWorker.ready;
          const key = Uint8Array.from(atob(data.public_key.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4-data.public_key.length%4)%4)), c => c.charCodeAt(0));
          const sub = await registration.pushManager.getSubscription() || await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
          await api('/subscription', { ...sub.toJSON(), device: ios ? 'ios' : 'browser', enabled: true }, 'POST', bid);
          status.textContent = '기기 등록됨 · 아래에서 받을 알림을 켜주세요.';
        });
        action('이 기기 알림 해지', async () => {
          const reg = await navigator.serviceWorker.getRegistration('/static/apps/obys/');
          const sub = await reg?.pushManager.getSubscription();
          if (sub) { await api('/subscription', { ...sub.toJSON(), enabled: false }, 'POST', bid); await sub.unsubscribe(); }
          status.textContent = '이 기기 알림 해지됨';
        });
        for (const type of data.types) {
          const label = document.createElement('label'); label.style.display = 'block';
          const input = document.createElement('input'); input.type = 'checkbox'; input.checked = admin ? type.business_enabled : type.enabled;
          input.onchange = async () => { input.disabled = true; try {
            await api('', { business_policy: admin, preferences: { [type.type_key]: input.checked } }, 'PUT', bid);
          } catch (e) { input.checked = !input.checked; status.textContent = e.message; } finally { input.disabled = false; } };
          label.append(input, document.createTextNode(type.name + (!type.business_enabled && !admin ? ' (사업자 설정 꺼짐)' : ''))); content.append(label);
        }
        if (admin) {
          action('본인에게 시험 발송', async () => { const r = await api('/test', {}, 'POST', bid); status.textContent = r.sent ? '시험 발송 완료' : (r.disabled || '등록된 본인 기기를 확인하세요.'); });
          const employees = await api('/employees', null, 'GET', bid);
          for (const emp of employees.items) {
            const row = document.createElement('p'); row.textContent = emp.employee_name + ': ' + (emp.subscribed ? '알림 구독 중' : '미구독'); content.append(row);
          }
        }
      } catch (e) { content.textContent = e.message; } finally { button.disabled = false; }
    };
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready); else ready();
})();
