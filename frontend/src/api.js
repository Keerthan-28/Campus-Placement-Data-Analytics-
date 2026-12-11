export async function apiRequest(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const response = await fetch(path, {
    ...options,
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
  });
  const contentType = response.headers.get('content-type') || '';
  let payload = null;
  if (contentType.includes('application/json')) {
    payload = await response.json();
  } else if (response.status !== 204) {
    if (response.ok) {
      throw new Error('The server returned an unexpected response.');
    }
    if (response.status >= 500) {
      payload = { detail: 'The placement API is temporarily unavailable. Refresh to check your upload history before retrying.' };
    }
  }
  if (!response.ok) {
    const detail = payload?.detail;
    const message = typeof detail === 'string' ? detail : detail?.message;
    const error = new Error(message || 'The request could not be completed.');
    error.status = response.status;
    error.detail = detail;
    throw error;
  }
  return payload;
}
