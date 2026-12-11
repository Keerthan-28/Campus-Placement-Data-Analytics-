import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import {
  BrainCircuit,
  CheckSquare,
  FileClock,
  GitPullRequestArrow,
  KeyRound,
  LayoutDashboard,
  LogOut,
  ShieldAlert,
  SlidersHorizontal,
  Upload,
  UserCog,
  Users,
} from 'lucide-react';
import DatasetUpload from './DatasetUpload.jsx';
import {
  DashboardPage as AnalyticsDashboard,
  RequirementApprovalsPage,
  RequirementsPage,
} from './Dashboard.jsx';
import ValidationReview from './ValidationReview.jsx';
import { apiRequest } from './api.js';
import './style.css';

const institutionName = import.meta.env.VITE_INSTITUTION_NAME?.trim()
  || 'College Placement Office';

const navigation = [
  { path: '/dashboard', label: 'Dashboard', permission: 'dashboards:read', icon: LayoutDashboard },
  { path: '/students', label: 'Students', permission: 'students:read', icon: Users },
  { path: '/datasets', label: 'Dataset uploads', permission: 'datasets:upload', alternatePermission: 'datasets:delete', icon: Upload },
  { path: '/workflows', label: 'Workflow review', permission: 'validation:correct', icon: GitPullRequestArrow },
  { path: '/predictions', label: 'Predictions', permission: 'predictions:read', icon: BrainCircuit },
  { path: '/requirements', label: 'Requirements', permission: 'requirements:submit', icon: SlidersHorizontal },
  { path: '/validation', label: 'Validation issues', permission: 'validation:correct', icon: ShieldAlert },
  { path: '/approvals', label: 'Requirement approvals', permission: 'requirements:approve', icon: CheckSquare },
  { path: '/permissions', label: 'Permissions', permission: 'permissions:manage', icon: KeyRound },
  { path: '/users', label: 'User management', permission: 'users:manage', icon: UserCog },
  { path: '/audit', label: 'Audit information', permission: 'audit:read', icon: FileClock },
];

const roleLabels = {
  administrator: 'Administrator',
  placement_staff: 'Placement Officer',
  authorized_reviewer: 'Authorized Reviewer',
};

function canOpen(item, user) {
  return user.permissions.includes(item.permission) || user.permissions.includes(item.alternatePermission);
}

function homePath(user) {
  if (user.permissions.includes('dashboards:read')) return '/dashboard';
  if (user.permissions.includes('users:manage')) return '/users';
  if (user.permissions.includes('students:read')) return '/students';
  return navigation.find((item) => canOpen(item, user))?.path || '/login';
}

function LoginPage({ onLogin }) {
  const [identifier, setIdentifier] = useState('');
  const [password, setPassword] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');

  async function submit(event) {
    event.preventDefault();
    setPending(true);
    setError('');
    try {
      await onLogin(identifier, password);
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="flex min-h-screen items-center justify-center px-5 py-12">
      <section className="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-8 shadow-sm">
        <div className="mb-8">
          <p className="text-sm font-semibold uppercase tracking-[0.16em] text-indigo-700">
            {institutionName}
          </p>
          <h1 className="mt-3 text-3xl font-semibold tracking-tight">
            Campus Placement Management System
          </h1>
          <p className="mt-2 text-sm text-slate-600">
            Authorized Personnel Only
          </p>
        </div>
        <form className="space-y-5" onSubmit={submit}>
          <label className="block text-sm font-medium">
            Official email or username
            <input
              autoComplete="username"
              className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5"
              maxLength={320}
              onChange={(event) => setIdentifier(event.target.value)}
              placeholder="Official email or username"
              required
              type="text"
              value={identifier}
            />
          </label>
          <label className="block text-sm font-medium">
            Password
            <input
              autoComplete="current-password"
              className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5"
              maxLength={128}
              onChange={(event) => setPassword(event.target.value)}
              required
              type="password"
              value={password}
            />
          </label>
          {error && (
            <p aria-live="polite" className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-800">
              {error}
            </p>
          )}
          <button
            className="w-full rounded-lg bg-indigo-700 px-4 py-3 font-semibold text-white hover:bg-indigo-800 disabled:opacity-50"
            disabled={pending}
            type="submit"
          >
            {pending ? 'Authenticating…' : 'Secure sign in'}
          </button>
        </form>
      </section>
    </main>
  );
}

function StudentLookup() {
  const [studentId, setStudentId] = useState('');
  const [student, setStudent] = useState(null);
  const [error, setError] = useState('');

  async function submit(event) {
    event.preventDefault();
    setError('');
    setStudent(null);
    try {
      const query = new URLSearchParams({ identifier: studentId.trim() });
      setStudent(await apiRequest(`/api/students?${query}`));
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  return (
    <section className="max-w-3xl">
      <h1 className="text-2xl font-semibold">Student record</h1>
      <p className="mt-2 text-slate-600">Student details are available only to authorized placement and review roles.</p>
      <form className="mt-6 flex flex-col gap-3 sm:flex-row" onSubmit={submit}>
        <label className="sr-only" htmlFor="student-id">Student number or record UUID</label>
        <input
          className="min-w-0 flex-1 rounded-lg border border-slate-300 px-3 py-2.5"
          id="student-id"
          onChange={(event) => setStudentId(event.target.value)}
          placeholder="Student number or record UUID"
          maxLength={80}
          required
          value={studentId}
        />
        <button className="rounded-lg bg-indigo-700 px-4 py-2.5 font-medium text-white" type="submit">
          Find record
        </button>
      </form>
      {error && <p role="alert" className="mt-4 text-sm text-red-800">{error}</p>}
      {student && (
        <dl className="mt-6 grid gap-4 rounded-xl border border-slate-200 bg-white p-5 sm:grid-cols-2">
          {[
            ['Name', student.full_name],
            ['Student number', student.student_number],
            ['Email', student.email],
            ['Phone', student.phone],
            ['Department', student.department],
            ['Program', student.program],
            ['Graduation year', student.graduation_year],
          ].map(([label, value]) => (
            <div key={label}>
              <dt className="text-sm text-slate-500">{label}</dt>
              <dd className="mt-1 font-medium">{value || '—'}</dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

function UserManagement({ csrfToken, currentUserId }) {
  const [users, setUsers] = useState([]);
  const [roles, setRoles] = useState([]);
  const [selectedRoles, setSelectedRoles] = useState(['placement_staff']);
  const [form, setForm] = useState({
    email: '',
    username: '',
    full_name: '',
    password: '',
  });
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  async function refresh() {
    const [userRows, roleRows] = await Promise.all([
      apiRequest('/api/admin/users'),
      apiRequest('/api/admin/roles'),
    ]);
    setUsers(userRows);
    setRoles(roleRows);
  }

  useEffect(() => {
    refresh().catch((requestError) => setError(requestError.message));
  }, []);

  async function createUser(event) {
    event.preventDefault();
    setError('');
    setNotice('');
    try {
      await apiRequest('/api/admin/users', {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({
          ...form,
          username: form.username.trim() || null,
          roles: selectedRoles,
        }),
      });
      setForm({ email: '', username: '', full_name: '', password: '' });
      setNotice('User created.');
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  async function toggleActive(user) {
    setError('');
    setNotice('');
    try {
      await apiRequest(`/api/admin/users/${user.id}`, {
        method: 'PATCH',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({ is_active: !user.is_active }),
      });
      setNotice('User status updated.');
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  return (
    <section className="max-w-5xl">
      <h1 className="text-2xl font-semibold">User management</h1>
      <p className="mt-2 text-slate-600">Create accounts and assign predefined roles. The last active administrator cannot be removed.</p>
      {error && <p role="alert" className="mt-4 text-sm text-red-800">{error}</p>}
      {notice && <p role="status" className="mt-4 text-sm text-emerald-800">{notice}</p>}
      <form className="mt-6 grid gap-4 rounded-xl border border-slate-200 bg-white p-5 md:grid-cols-2" onSubmit={createUser}>
        <label className="text-sm font-medium">
          Full name
          <input className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2" maxLength={200} onChange={(event) => setForm({ ...form, full_name: event.target.value })} required value={form.full_name} />
        </label>
        <label className="text-sm font-medium">
          Email
          <input autoComplete="off" className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2" maxLength={320} onChange={(event) => setForm({ ...form, email: event.target.value })} required type="email" value={form.email} />
        </label>
        <label className="text-sm font-medium">
          Official username (optional)
          <input autoComplete="off" className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2" maxLength={80} minLength={3} onChange={(event) => setForm({ ...form, username: event.target.value })} value={form.username} />
        </label>
        <label className="text-sm font-medium">
          Temporary password
          <input autoComplete="new-password" className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2" maxLength={128} minLength={12} onChange={(event) => setForm({ ...form, password: event.target.value })} required type="password" value={form.password} />
        </label>
        <fieldset className="text-sm">
          <legend className="font-medium">Roles</legend>
          <div className="mt-2 flex flex-wrap gap-4">
            {roles.map((role) => (
              <label className="flex items-center gap-2" key={role.name}>
                <input
                  checked={selectedRoles.includes(role.name)}
                  onChange={(event) => setSelectedRoles(event.target.checked
                    ? [...selectedRoles, role.name]
                    : selectedRoles.filter((name) => name !== role.name))}
                  type="checkbox"
                />
                {roleLabels[role.name] || role.name}
              </label>
            ))}
          </div>
        </fieldset>
        <button className="w-fit rounded-lg bg-indigo-700 px-4 py-2.5 font-medium text-white md:col-span-2" type="submit">
          Create user
        </button>
      </form>
      <div className="mt-6 overflow-x-auto rounded-xl border border-slate-200 bg-white">
        <table className="w-full min-w-[620px] text-left text-sm">
          <thead className="border-b border-slate-200 bg-slate-50 text-slate-600">
            <tr><th className="px-4 py-3">User</th><th className="px-4 py-3">Roles</th><th className="px-4 py-3">Status</th><th className="px-4 py-3">Action</th></tr>
          </thead>
          <tbody>
            {users.map((user) => (
              <tr className="border-b border-slate-100 last:border-0" key={user.id}>
                <td className="px-4 py-3">
                  {user.full_name}
                  <span className="block text-slate-500">{user.email}</span>
                  {user.username && <span className="block text-slate-500">@{user.username}</span>}
                </td>
                <td className="px-4 py-3">{user.roles.map((role) => roleLabels[role] || role).join(', ')}</td>
                <td className="px-4 py-3">{user.is_active ? 'Active' : 'Disabled'}</td>
                <td className="px-4 py-3">
                  <button
                    className="rounded-md border border-slate-300 px-3 py-1.5 disabled:opacity-50"
                    disabled={user.id === currentUserId}
                    onClick={() => toggleActive(user)}
                    type="button"
                  >
                    {user.is_active ? 'Disable' : 'Enable'}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function RolePermissions() {
  const [roles, setRoles] = useState([]);
  const [error, setError] = useState('');

  useEffect(() => {
    apiRequest('/api/admin/roles')
      .then(setRoles)
      .catch((requestError) => setError(requestError.message));
  }, []);

  return (
    <section className="max-w-4xl">
      <h1 className="text-2xl font-semibold">Role permissions</h1>
      <p className="mt-2 text-slate-600">Permissions are fixed by the application; administrators assign them through user roles.</p>
      {error && <p role="alert" className="mt-4 text-sm text-red-800">{error}</p>}
      <div className="mt-6 grid gap-4 md:grid-cols-3">
        {roles.map((role) => (
          <article className="rounded-xl border border-slate-200 bg-white p-5" key={role.name}>
            <h2 className="font-semibold">{roleLabels[role.name] || role.name}</h2>
            <p className="mt-2 text-sm text-slate-600">{role.description}</p>
            <ul className="mt-4 space-y-2 text-sm">
              {role.permissions.map((permission) => <li key={permission}>{permission.replace(':', ' · ')}</li>)}
            </ul>
          </article>
        ))}
      </div>
    </section>
  );
}

function AuditInformation() {
  const [entries, setEntries] = useState([]);
  const [error, setError] = useState('');

  useEffect(() => {
    apiRequest('/api/admin/audit')
      .then(setEntries)
      .catch((requestError) => setError(requestError.message));
  }, []);

  return (
    <section className="max-w-5xl">
      <h1 className="text-2xl font-semibold">Audit information</h1>
      {error && <p role="alert" className="mt-4 text-sm text-red-800">{error}</p>}
      <div className="mt-6 overflow-x-auto rounded-xl border border-slate-200 bg-white">
        <table className="w-full min-w-[600px] text-left text-sm">
          <thead className="border-b border-slate-200 bg-slate-50 text-slate-600">
            <tr><th className="px-4 py-3">Time</th><th className="px-4 py-3">Action</th><th className="px-4 py-3">Entity</th><th className="px-4 py-3">Actor</th></tr>
          </thead>
          <tbody>
            {entries.map((entry) => (
              <tr className="border-b border-slate-100 last:border-0" key={entry.id}>
                <td className="px-4 py-3">{new Date(entry.created_at).toLocaleString()}</td>
                <td className="px-4 py-3">{entry.action}</td>
                <td className="px-4 py-3">{entry.entity_type}</td>
                <td className="px-4 py-3">{entry.actor_user_id || 'System'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function PredictionPage({ csrfToken }) {
  const [models, setModels] = useState([]);
  const [studentId, setStudentId] = useState('');
  const [salaryUnit, setSalaryUnit] = useState('');
  const [prediction, setPrediction] = useState(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    apiRequest('/api/predictions/models')
      .then(setModels)
      .catch((requestError) => setError(requestError.message));
  }, []);

  async function submit(event) {
    event.preventDefault();
    setError('');
    setPrediction(null);
    setLoading(true);
    try {
      setPrediction(await apiRequest(
        `/api/predictions/students/${encodeURIComponent(studentId.trim())}`,
        {
          method: 'POST',
          headers: { 'X-CSRF-Token': csrfToken },
          body: JSON.stringify({ salary_unit: salaryUnit || null }),
        },
      ));
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setLoading(false);
    }
  }

  return (
    <section className="max-w-5xl">
      <h1 className="text-2xl font-semibold">Placement predictions</h1>
      <p className="mt-2 text-slate-600">
        Predictions use the latest accepted student record and versioned models. They are estimates, not guarantees.
      </p>
      <form className="mt-6 grid gap-4 rounded-xl border border-slate-200 bg-white p-5 sm:grid-cols-[1fr_auto_auto]" onSubmit={submit}>
        <label className="text-sm font-medium">
          Student number or record UUID
          <input
            className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5"
            onChange={(event) => setStudentId(event.target.value)}
            maxLength={80}
            required
            value={studentId}
          />
        </label>
        <label className="text-sm font-medium">
          Salary estimate unit
          <select
            className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5"
            onChange={(event) => setSalaryUnit(event.target.value)}
            value={salaryUnit}
          >
            <option value="">Do not estimate salary</option>
            <option value="INR/year">INR/year</option>
            <option value="USD/year">USD/year</option>
            <option value="EUR/year">EUR/year</option>
          </select>
        </label>
        <button className="self-end rounded-lg bg-indigo-700 px-4 py-2.5 font-semibold text-white disabled:opacity-50" disabled={loading} type="submit">
          {loading ? 'Predicting…' : 'Generate prediction'}
        </button>
      </form>
      {error && <p className="mt-4 text-sm text-red-800" role="alert">{error}</p>}
      {prediction && (
        <section className="mt-6 rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="font-semibold">Prediction result</h2>
          <dl className="mt-4 grid gap-4 sm:grid-cols-2">
            <div>
              <dt className="text-sm text-slate-500">Placement outcome</dt>
              <dd className="mt-1 font-medium">{prediction.predicted_placement ? 'Placed' : 'Not placed'}</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Placement probability</dt>
              <dd className="mt-1 font-medium">{(prediction.placement_probability * 100).toFixed(1)}%</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Model version</dt>
              <dd className="mt-1 break-all font-mono text-xs">{prediction.model_version_id}</dd>
            </div>
            <div>
              <dt className="text-sm text-slate-500">Estimated annual salary</dt>
              <dd className="mt-1 font-medium">
                {prediction.estimated_annual_salary === null
                  ? prediction.salary_prediction_reason || 'Not requested'
                  : `${prediction.estimated_annual_salary.toLocaleString()} ${prediction.salary_unit}`}
              </dd>
            </div>
          </dl>
        </section>
      )}
      <section className="mt-6">
        <h2 className="text-lg font-semibold">Trained model versions</h2>
        {models.length ? (
          <div className="mt-3 grid gap-4 lg:grid-cols-2">
            {models.map((model) => {
              const metrics = model.metrics || {};
              const classification = metrics.task === 'placement_classification';
              const hasClassifierMetrics = classification
                && ['accuracy', 'precision', 'recall', 'f1'].every(
                  (key) => typeof metrics[key] === 'number' && Number.isFinite(metrics[key]),
                );
              const hasRegressorMetrics = metrics.task === 'salary_regression'
                && ['mae', 'rmse', 'r_squared'].every(
                  (key) => typeof metrics[key] === 'number' && Number.isFinite(metrics[key]),
                );
              return (
                <article className="rounded-xl border border-slate-200 bg-white p-5" key={model.id}>
                  <h3 className="font-medium">{model.algorithm}</h3>
                  <p className="mt-1 break-all font-mono text-xs text-slate-500">{model.model_name} · {model.version}</p>
                  <p className="mt-2 text-sm text-slate-600">
                    {hasClassifierMetrics
                      ? `Held-out accuracy ${metrics.accuracy.toFixed(3)} · precision ${metrics.precision.toFixed(3)} · recall ${metrics.recall.toFixed(3)} · F1 ${metrics.f1.toFixed(3)}`
                      : hasRegressorMetrics
                        ? `Held-out MAE ${metrics.mae.toFixed(2)} · RMSE ${metrics.rmse.toFixed(2)} · R² ${metrics.r_squared.toFixed(3)}`
                        : 'Evaluation metrics unavailable'}
                  </p>
                  <p className="mt-1 text-xs text-slate-500">
                    {metrics.training_data_count} training · {metrics.held_out_test_count} held-out
                    {metrics.salary_unit ? ` · ${metrics.salary_unit}` : ''}
                  </p>
                  {metrics.missing_feature_attributes?.length > 0 && (
                    <p className="mt-2 text-xs text-amber-800">
                      No observed training values for: {metrics.missing_feature_attributes.join(', ')}
                    </p>
                  )}
                  {metrics.grouped_permutation_importance?.length > 0 && (
                    <ul className="mt-3 space-y-1 text-xs text-slate-600">
                      {metrics.grouped_permutation_importance.map((item) => (
                        <li key={item.feature}>{item.feature}: {Number(item.importance_mean).toFixed(4)} grouped permutation importance</li>
                      ))}
                    </ul>
                  )}
                </article>
              );
            })}
          </div>
        ) : (
          <p className="mt-3 rounded-xl border border-slate-200 bg-white p-5 text-sm text-slate-600">
            No model versions are available yet. Models are trained from accepted, labeled placement records.
          </p>
        )}
      </section>
    </section>
  );
}

function App() {
  const [auth, setAuth] = useState(null);
  const [checking, setChecking] = useState(true);
  const [error, setError] = useState('');
  const [route, setRoute] = useState(window.location.pathname);

  useEffect(() => {
    let active = true;
    apiRequest('/api/auth/me')
      .then((result) => {
        if (active) {
          setAuth(result);
          if (window.location.pathname === '/' || window.location.pathname === '/login') {
            const path = homePath(result.user);
            window.history.replaceState({}, '', path);
            setRoute(path);
          }
        }
      })
      .catch((requestError) => {
        if (!active) return;
        if (requestError.status === 401) {
          window.history.replaceState({}, '', '/login');
          setRoute('/login');
        } else {
          setError(requestError.message);
        }
      })
      .finally(() => {
        if (active) setChecking(false);
      });
    const onPopState = () => setRoute(window.location.pathname);
    window.addEventListener('popstate', onPopState);
    return () => {
      active = false;
      window.removeEventListener('popstate', onPopState);
    };
  }, []);

  useEffect(() => {
    if (!auth) return;
    const allowed = navigation.some(
      (item) => item.path === route && canOpen(item, auth.user),
    );
    if (!allowed) {
      const path = homePath(auth.user);
      window.history.replaceState({}, '', path);
      setRoute(path);
    }
  }, [auth, route]);

  function navigate(path) {
    window.history.pushState({}, '', path);
    setRoute(path);
  }

  async function login(identifier, password) {
    const result = await apiRequest('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ identifier, password }),
    });
    setAuth(result);
    setError('');
    navigate(homePath(result.user));
  }

  async function logout() {
    setError('');
    try {
      await apiRequest('/api/auth/logout', {
        method: 'POST',
        headers: { 'X-CSRF-Token': auth.csrf_token },
      });
      setAuth(null);
      navigate('/login');
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  if (checking) {
    return <main className="p-8 text-slate-600" role="status">Checking your session…</main>;
  }
  if (!auth) {
    return (
      <>
        {error && <p role="alert" className="fixed inset-x-4 top-4 mx-auto max-w-md rounded-lg bg-red-50 p-3 text-sm text-red-800">{error}</p>}
        <LoginPage onLogin={login} />
      </>
    );
  }

  const allowedNavigation = navigation.filter((item) => canOpen(item, auth.user));
  const activePage = allowedNavigation.find((item) => item.path === route);
  let content = (
    <section className="max-w-3xl">
      <h1 className="text-2xl font-semibold">{activePage?.label || 'Page unavailable'}</h1>
      <p className="mt-3 rounded-xl border border-slate-200 bg-white p-5 text-slate-600">
        This page is not available for your current role permissions.
      </p>
    </section>
  );
  if (route === '/dashboard' && auth.user.permissions.includes('dashboards:read')) {
    content = <AnalyticsDashboard csrfToken={auth.csrf_token} />;
  } else if (route === '/students' && auth.user.permissions.includes('students:read')) {
    content = <StudentLookup />;
  } else if (route === '/predictions' && auth.user.permissions.includes('predictions:read')) {
    content = <PredictionPage csrfToken={auth.csrf_token} />;
  } else if (route === '/datasets' && (
    auth.user.permissions.includes('datasets:upload') || auth.user.permissions.includes('datasets:delete')
  )) {
    content = (
      <DatasetUpload
        canUpload={auth.user.permissions.includes('datasets:upload')}
        canDelete={auth.user.permissions.includes('datasets:delete')}
        canReview={auth.user.permissions.includes('validation:correct')}
        csrfToken={auth.csrf_token}
      />
    );
  } else if (route === '/workflows' && auth.user.permissions.includes('validation:correct')) {
    content = <DatasetUpload canUpload={false} canReview canDelete={auth.user.permissions.includes('datasets:delete')} csrfToken={auth.csrf_token} />;
  } else if (route === '/validation' && auth.user.permissions.includes('validation:correct')) {
    content = <ValidationReview csrfToken={auth.csrf_token} />;
  } else if (route === '/users' && auth.user.permissions.includes('users:manage')) {
    content = <UserManagement csrfToken={auth.csrf_token} currentUserId={auth.user.id} />;
  } else if (route === '/permissions' && auth.user.permissions.includes('permissions:manage')) {
    content = <RolePermissions />;
  } else if (route === '/audit' && auth.user.permissions.includes('audit:read')) {
    content = <AuditInformation />;
  } else if (route === '/requirements' && auth.user.permissions.includes('requirements:submit')) {
    content = <RequirementsPage csrfToken={auth.csrf_token} />;
  } else if (route === '/approvals' && auth.user.permissions.includes('requirements:approve')) {
    content = <RequirementApprovalsPage csrfToken={auth.csrf_token} />;
  }

  return (
    <div className="min-h-screen md:flex">
      <aside className="border-b border-slate-200 bg-white p-5 md:min-h-screen md:w-64 md:border-b-0 md:border-r">
        <a className="text-lg font-semibold tracking-tight" href={homePath(auth.user)} onClick={(event) => { event.preventDefault(); navigate(homePath(auth.user)); }}>
          {institutionName}
        </a>
        <p className="mt-1 text-sm text-slate-500">{auth.user.full_name}</p>
        <div className="mt-3 flex flex-wrap gap-2">
          {auth.user.roles.map((role) => (
            <span className="rounded-full bg-indigo-50 px-2.5 py-1 text-xs font-medium text-indigo-800" key={role}>
              {roleLabels[role] || role}
            </span>
          ))}
        </div>
        <nav aria-label="Application" className="mt-6 flex gap-2 overflow-x-auto md:flex-col">
          {allowedNavigation.map((item) => {
            const NavIcon = item.icon;
            return (
              <a
                aria-current={route === item.path ? 'page' : undefined}
                className={`flex shrink-0 items-center gap-2.5 rounded-lg px-3 py-2 text-sm font-medium ${route === item.path ? 'bg-indigo-50 text-indigo-800' : 'text-slate-600 hover:bg-slate-50'}`}
                href={item.path}
                key={item.path}
                onClick={(event) => { event.preventDefault(); navigate(item.path); }}
              >
                {NavIcon && <NavIcon aria-hidden="true" className="h-4 w-4 shrink-0" />}
                <span>{item.label}</span>
              </a>
            );
          })}
        </nav>
        <button className="mt-6 inline-flex items-center gap-2 rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium" onClick={logout} type="button">
          <LogOut aria-hidden="true" className="h-4 w-4" />
          <span>Sign out</span>
        </button>
      </aside>
      <main className="min-w-0 flex-1 px-5 py-8 md:px-10">
        {error && <p role="alert" className="mb-5 rounded-lg bg-red-50 p-3 text-sm text-red-800">{error}</p>}
        {content}
      </main>
    </div>
  );
}

createRoot(document.getElementById('root')).render(<App />);
