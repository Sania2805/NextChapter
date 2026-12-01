import { useEffect, useRef, useState } from 'react';

let sdk;
function loadGoogle() {
  if (window.google?.accounts?.id) return Promise.resolve(window.google);
  if (!sdk) sdk = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = 'https://accounts.google.com/gsi/client';
    script.async = true;
    script.onload = () => resolve(window.google);
    script.onerror = () => { script.remove(); sdk = null; reject(new Error('Could not load Google sign-in. Refresh to try again.')); };
    document.head.appendChild(script);
  });
  return sdk;
}

export function GoogleSignIn({ onCredential, disabled }) {
  const container = useRef(null);
  const callback = useRef(onCredential);
  const blocked = useRef(disabled);
  const [error, setError] = useState('');
  callback.current = onCredential;
  blocked.current = disabled;
  const clientId = import.meta.env.VITE_GOOGLE_CLIENT_ID;
  useEffect(() => {
    if (!clientId) return;
    let active = true;
    const target = container.current;
    loadGoogle().then(google => {
      if (!active) return;
      google.accounts.id.initialize({
        client_id: clientId,
        auto_select: false,
        callback: result => { if (active && !blocked.current) callback.current(result.credential); },
      });
      google.accounts.id.renderButton(target, { theme: 'outline', size: 'large', text: 'continue_with', width: 280 });
    }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; target?.replaceChildren(); };
  }, [clientId]);
  if (!clientId) return <p role="status">Google sign-in is being set up. Please try again once configuration is complete.</p>;
  return <>{error && <p role="alert">{error}</p>}<div ref={container} inert={disabled} aria-busy={disabled} /></>;
}
