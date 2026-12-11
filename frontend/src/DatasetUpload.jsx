import React, { useEffect, useState } from 'react';
import { RefreshCw, Upload } from 'lucide-react';

import { apiRequest } from './api.js';

const FALLBACK_LIMIT_MB = 25;
const CANONICAL_ATTRIBUTES = [
  ['student_id', 'Student identifier'],
  ['cohort', 'Cohort'],
  ['branch', 'Branch'],
  ['cgpa', 'CGPA'],
  ['grading_scale', 'Grading scale'],
  ['internship_count', 'Internship count'],
  ['skills', 'Skills'],
  ['placement_status', 'Placement status'],
  ['annual_salary', 'Annual salary'],
];

function formatBytes(bytes) {
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

function fileKey(file) {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

export default function DatasetUpload({ csrfToken, canUpload = true, canReview = false, canDelete = false }) {
  const [files, setFiles] = useState([]);
  const [uploads, setUploads] = useState([]);
  const [issues, setIssues] = useState({});
  const [deletingUploadId, setDeletingUploadId] = useState(null);
  const [limitMb, setLimitMb] = useState(FALLBACK_LIMIT_MB);
  const [dragging, setDragging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [resumeForms, setResumeForms] = useState({});
  const [resumingWorkflowId, setResumingWorkflowId] = useState(null);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  async function refresh() {
    const [history, limits] = await Promise.all([
      apiRequest('/api/uploads'),
      canUpload ? apiRequest('/api/uploads/limits') : Promise.resolve(null),
    ]);
    setUploads(history);
    if (limits) setLimitMb(limits.max_size_mb);
  }

  useEffect(() => {
    refresh().catch((requestError) => setError(requestError.message));
  }, []);

  useEffect(() => {
    if (!uploads.some((upload) => ['queued', 'running'].includes(upload.workflow?.status))) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      refresh().catch((requestError) => setError(requestError.message));
    }, 4000);
    return () => window.clearInterval(timer);
  }, [uploads]);

  function addFiles(fileList) {
    const selected = Array.from(fileList);
    setFiles((current) => {
      const byKey = new Map(current.map((file) => [fileKey(file), file]));
      selected.forEach((file) => byKey.set(fileKey(file), file));
      return [...byKey.values()];
    });
    setError('');
    setMessage('');
  }

  async function uploadSelected() {
    setBusy(true);
    setError('');
    setMessage('');
    const outcomes = [];
    for (const file of files) {
      const extension = `.${file.name.split('.').pop().toLowerCase()}`;
      if (!['.csv', '.xlsx', '.xls'].includes(extension)) {
        outcomes.push(`${file.name}: only CSV, XLSX, and XLS files are supported.`);
        continue;
      }
      if (file.size > limitMb * 1024 * 1024) {
        outcomes.push(`${file.name}: file exceeds the ${limitMb} MiB limit.`);
        continue;
      }

      const formData = new FormData();
      formData.append('file', file);
      try {
        const result = await apiRequest('/api/uploads', {
          method: 'POST',
          headers: { 'X-CSRF-Token': csrfToken },
          body: formData,
        });
        outcomes.push(`${file.name}: accepted and queued (${result.id}).`);
      } catch (requestError) {
        const uploadId = requestError.detail?.upload_id;
        outcomes.push(
          `${file.name}: ${requestError.message}${uploadId ? ` Upload ID: ${uploadId}.` : ''}`,
        );
      }
    }

    setFiles([]);
    setBusy(false);
    if (outcomes.length) setMessage(outcomes.join('\n'));
    try {
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  async function deleteUpload(upload) {
    if (!window.confirm(`Permanently delete "${upload.original_filename}" and its imported placement data? Student profiles and historical models will be kept.`)) return;
    setDeletingUploadId(upload.id);
    setError('');
    setMessage('');
    try {
      await apiRequest(`/api/uploads/${upload.id}`, {
        method: 'DELETE',
        headers: { 'X-CSRF-Token': csrfToken },
      });
      setUploads((current) => current.filter((item) => item.id !== upload.id));
      setMessage(`Deleted ${upload.original_filename}.`);
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setDeletingUploadId(null);
    }
  }

  async function showIssues(uploadId) {
    setError('');
    try {
      const result = await apiRequest(`/api/uploads/${uploadId}/validation-issues`);
      setIssues((current) => ({ ...current, [uploadId]: result }));
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  function updateResumeForm(workflowId, field, value) {
    setResumeForms((current) => ({
      ...current,
      [workflowId]: { ...current[workflowId], [field]: value },
    }));
  }

  async function resumeWorkflow(upload) {
    const workflow = upload.workflow;
    const form = resumeForms[workflow.workflow_id] || {};
    setError('');
    setMessage('');
    setResumingWorkflowId(workflow.workflow_id);
    try {
      const details = workflow.clarification_details || {};
      let payload;
      if (details.type === 'dataset_structure') {
        payload = {
          ...(form.sheet_name ? { sheet_name: form.sheet_name } : {}),
          ...(form.header_row ? { header_row: Number(form.header_row) } : {}),
          ...(form.confirm_placement_dataset
            ? { confirm_placement_dataset: true }
            : {}),
        };
      } else if (details.type === 'dataset_units') {
        payload = Object.fromEntries(
          ['grading_scale', 'salary_unit'].filter((field) => form[field]).map((field) => [field, form[field]]),
        );
      } else {
        const mappings = {};
        (details.pending_fields || []).forEach((field) => {
          if (form[field] !== undefined && form[field] !== '') {
            mappings[field] = Number(form[field]);
          }
        });
        payload = { column_mappings: mappings };
      }
      const result = await apiRequest(`/api/workflows/${workflow.workflow_id}/resume`, {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify(payload),
      });
      setMessage(`${upload.original_filename}: clarification accepted; workflow queued.`);
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setResumingWorkflowId(null);
    }
  }

  return (
    <section className="max-w-5xl">
      <h1 className="text-2xl font-semibold">{canUpload ? 'Upload dataset' : canReview ? 'Workflow review' : 'Dataset uploads'}</h1>
      <p className="mt-2 text-slate-600">
        {canUpload
          ? 'Upload CSV or Excel files without a fixed column template. The agent automatically inspects, maps, validates, and stores accepted records.'
          : canReview
            ? 'Review dataset processing progress and resolve workflow clarification requests.'
            : 'View and manage uploaded datasets.'}
      </p>

      {canUpload && <div
        className={`mt-6 rounded-xl border-2 border-dashed p-8 text-center transition ${dragging ? 'border-indigo-600 bg-indigo-50' : 'border-slate-300 bg-white'}`}
        onDragEnter={(event) => { event.preventDefault(); setDragging(true); }}
        onDragOver={(event) => { event.preventDefault(); setDragging(true); }}
        onDragLeave={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget)) setDragging(false);
        }}
        onDrop={(event) => {
          event.preventDefault();
          setDragging(false);
          addFiles(event.dataTransfer.files);
        }}
      >
        <p className="text-lg font-medium">Drop dataset files here</p>
        <p className="mt-2 text-sm text-slate-600">CSV, XLSX, or XLS · Up to {limitMb} MiB per file</p>
        <label className="mt-5 inline-flex cursor-pointer rounded-lg border border-slate-300 px-4 py-2.5 text-sm font-medium hover:bg-slate-50">
          Browse files
          <input
            accept=".csv,.xlsx,.xls"
            className="sr-only"
            multiple
            onChange={(event) => {
              addFiles(event.target.files);
              event.target.value = '';
            }}
            type="file"
          />
        </label>
      </div>}

      {canUpload && files.length > 0 && (
        <div className="mt-5 rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="font-semibold">Selected files ({files.length})</h2>
          <ul className="mt-3 divide-y divide-slate-100">
            {files.map((file) => (
              <li className="flex items-center justify-between gap-4 py-3 text-sm" key={fileKey(file)}>
                <span className="min-w-0 truncate">{file.name}</span>
                <span className="shrink-0 text-slate-500">{formatBytes(file.size)}</span>
              </li>
            ))}
          </ul>
          <button
            className="mt-3 inline-flex items-center gap-2 rounded-lg bg-indigo-700 px-4 py-2.5 font-medium text-white disabled:opacity-50"
            disabled={busy}
            onClick={uploadSelected}
            type="button"
          >
            <Upload aria-hidden="true" className="h-4 w-4" />
            <span>{busy ? 'Uploading…' : 'Upload selected'}</span>
          </button>
        </div>
      )}

      {error && <p className="mt-4 rounded-lg bg-red-50 p-3 text-sm text-red-800" role="alert">{error}</p>}
      {message && <pre className="mt-4 whitespace-pre-wrap rounded-lg bg-slate-100 p-3 text-sm text-slate-800" role="status">{message}</pre>}

      <div className="mt-8">
        <div className="flex items-center justify-between gap-4">
          <h2 className="text-lg font-semibold">Upload history</h2>
          <button className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium" onClick={() => refresh().catch((requestError) => setError(requestError.message))} type="button">
            <RefreshCw aria-hidden="true" className="h-4 w-4" />
            <span>Refresh</span>
          </button>
        </div>
        <div className="mt-4 overflow-x-auto rounded-xl border border-slate-200 bg-white">
          <table className="w-full min-w-[700px] text-left text-sm">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-600">
              <tr>
                <th className="px-4 py-3">File</th>
                <th className="px-4 py-3">Uploaded</th>
                <th className="px-4 py-3">Size</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Actions</th>
                <th className="px-4 py-3">Processing</th>
              </tr>
            </thead>
            <tbody>
              {uploads.map((upload) => (
                <React.Fragment key={upload.id}>
                  <tr className="border-b border-slate-100 last:border-0">
                    <td className="px-4 py-3">
                      <span className="font-medium">{upload.original_filename}</span>
                      <span className="block max-w-xs truncate text-xs text-slate-500" title={upload.sha256}>SHA-256 {upload.sha256}</span>
                      {upload.error_message && <span className="mt-1 block text-xs text-red-800">{upload.error_message}</span>}
                    </td>
                    <td className="px-4 py-3">{new Date(upload.uploaded_at).toLocaleString()}</td>
                    <td className="px-4 py-3">{formatBytes(upload.size_bytes)}</td>
                    <td className="px-4 py-3">
                      <span className="capitalize">{upload.workflow?.status || upload.status}</span>
                      {upload.workflow?.current_stage && <span className="block text-xs text-slate-500">Stage: {upload.workflow.current_stage.replaceAll('_', ' ')}</span>}
                      {!upload.workflow && upload.processing_job_status && <span className="block text-xs text-slate-500">Job: {upload.processing_job_status}</span>}
                    </td>
                    <td className="px-4 py-3">
                      {(canUpload || canReview) && <button className="rounded-md border border-slate-300 px-2.5 py-1.5" onClick={() => showIssues(upload.id)} type="button">
                        View issues
                      </button>}
                      {canDelete && (
                        <button
                          className="mt-2 block rounded-md border border-red-200 px-2.5 py-1.5 text-red-700 disabled:opacity-50"
                          disabled={Boolean(deletingUploadId) || ['queued', 'processing'].includes(upload.processing_job_status) || ['queued', 'running'].includes(upload.workflow?.status)}
                          onClick={() => deleteUpload(upload)}
                          type="button"
                        >
                          {deletingUploadId === upload.id ? 'Deleting…' : 'Delete'}
                        </button>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      {upload.workflow && (
                        <div className="min-w-40">
                          <div className="flex items-center justify-between text-xs text-slate-600">
                            <span>{upload.workflow.progress_percent}%</span>
                            <span>{upload.workflow.accepted_record_count} accepted · {upload.workflow.rejected_record_count} rejected · {upload.workflow.awaiting_clarification_record_count ?? 0} awaiting clarification</span>
                          </div>
                          <div className="mt-1 h-2 overflow-hidden rounded-full bg-slate-100">
                            <div className="h-full rounded-full bg-indigo-600" style={{ width: `${upload.workflow.progress_percent}%` }} />
                          </div>
                          {upload.workflow.analytics_results && (
                            <p className="mt-2 text-xs text-slate-600">
                              Placement rate: {upload.workflow.analytics_results.placement_percentage == null
                                ? 'Unavailable'
                                : `${upload.workflow.analytics_results.placement_percentage}%`}
                            </p>
                          )}
                          {upload.workflow.error_details?.message && (
                            <p className="mt-2 text-xs text-red-800">{upload.workflow.error_details.message}</p>
                          )}
                        </div>
                      )}
                      {upload.workflow?.status === 'awaiting_clarification' && (
                        <div className="mt-3 min-w-56 rounded-lg border border-amber-200 bg-amber-50 p-3">
                          <p className="text-sm font-medium text-amber-950">Reviewer clarification required</p>
                          <p className="mt-1 text-xs text-amber-900">{upload.workflow.clarification_details?.message}</p>
                          {!canReview ? (
                            <p className="mt-2 text-xs text-amber-900">
                              An authorized reviewer must resolve this clarification before processing can resume.
                            </p>
                          ) : (
                            <>
                              {upload.workflow.clarification_details?.type === 'dataset_structure' ? (
                                <div className="mt-3 space-y-2">
                                  {!!upload.workflow.clarification_details.worksheets?.length && (
                                    <label className="block text-xs font-medium">
                                      Worksheet
                                      <select
                                        className="mt-1 w-full rounded border border-amber-300 bg-white px-2 py-1.5"
                                        onChange={(event) => updateResumeForm(upload.workflow.workflow_id, 'sheet_name', event.target.value)}
                                        value={resumeForms[upload.workflow.workflow_id]?.sheet_name || ''}
                                      >
                                        <option value="">Select worksheet</option>
                                        {upload.workflow.clarification_details.worksheets.map((sheet) => <option key={sheet} value={sheet}>{sheet}</option>)}
                                      </select>
                                    </label>
                                  )}
                                  {!!upload.workflow.clarification_details.candidate_header_rows?.length && (
                                    <label className="block text-xs font-medium">
                                      Header row
                                      <select
                                        className="mt-1 w-full rounded border border-amber-300 bg-white px-2 py-1.5"
                                        onChange={(event) => updateResumeForm(upload.workflow.workflow_id, 'header_row', event.target.value)}
                                        value={resumeForms[upload.workflow.workflow_id]?.header_row || ''}
                                      >
                                        <option value="">Select header row</option>
                                        {upload.workflow.clarification_details.candidate_header_rows.map((row) => <option key={row} value={row}>Row {row}</option>)}
                                      </select>
                                    </label>
                                  )}
                                  {upload.workflow.clarification_details.dataset_type_confirmation_required && (
                                    <label className="flex items-start gap-2 text-xs">
                                      <input
                                        checked={Boolean(resumeForms[upload.workflow.workflow_id]?.confirm_placement_dataset)}
                                        className="mt-0.5"
                                        onChange={(event) => updateResumeForm(upload.workflow.workflow_id, 'confirm_placement_dataset', event.target.checked)}
                                        type="checkbox"
                                      />
                                      <span>Confirm this is a placement-record dataset.</span>
                                    </label>
                                  )}
                                </div>
                              ) : upload.workflow.clarification_details?.type === 'dataset_units' ? (
                                <div className="mt-3 space-y-2">
                                  {Object.entries(upload.workflow.clarification_details.dataset_questions).map(([field, count]) => (
                                    <label className="block text-xs font-medium" key={field}>
                                      {field === 'grading_scale' ? 'CGPA grading scale' : 'Annual salary unit'} ({count} records)
                                      <select
                                        className="mt-1 w-full rounded border border-amber-300 bg-white px-2 py-1.5"
                                        value={resumeForms[upload.workflow.workflow_id]?.[field] || ''}
                                        onChange={(event) => updateResumeForm(upload.workflow.workflow_id, field, event.target.value)}
                                      >
                                        <option value="">Select confirmed unit</option>
                                        {(field === 'grading_scale' ? ['4-point', '10-point', 'percentage'] : ['INR/year', 'USD/year', 'EUR/year']).map((unit) => (
                                          <option key={unit} value={unit}>{unit}</option>
                                        ))}
                                      </select>
                                    </label>
                                  ))}
                                </div>
                              ) : upload.workflow.clarification_details?.type === 'column_mapping' ? (
                                <div className="mt-3 space-y-2">
                                  {(upload.workflow.clarification_details.pending_fields || []).map((field) => (
                                    <label className="block text-xs font-medium" key={field}>
                                      {CANONICAL_ATTRIBUTES.find(([name]) => name === field)?.[1] || field}
                                      <select
                                        className="mt-1 w-full rounded border border-amber-300 bg-white px-2 py-1.5"
                                        onChange={(event) => updateResumeForm(upload.workflow.workflow_id, field, event.target.value)}
                                        value={resumeForms[upload.workflow.workflow_id]?.[field] || ''}
                                      >
                                        <option value="">Select source column</option>
                                        {(upload.workflow.clarification_details.columns || []).map((column) => (
                                          <option key={column.source_column_index} value={column.source_column_index}>
                                            {column.name}
                                          </option>
                                        ))}
                                      </select>
                                    </label>
                                  ))}
                                </div>
                              ) : (
                                <p className="mt-2 text-xs text-amber-900">
                                  Resolve the outstanding records in <a className="font-semibold underline" href="/validation">Validation issues</a>. The workflow resumes automatically after all issues are resolved.
                                </p>
                              )}
                              {['dataset_structure', 'column_mapping', 'dataset_units'].includes(upload.workflow.clarification_details?.type) && (
                                <button
                                  className="mt-3 rounded bg-amber-900 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
                                  disabled={resumingWorkflowId === upload.workflow.workflow_id}
                                  onClick={() => resumeWorkflow(upload)}
                                  type="button"
                                >
                                  {resumingWorkflowId === upload.workflow.workflow_id ? 'Submitting…' : 'Resolve and resume'}
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                  {upload.workflow && (
                    <tr className="border-b border-slate-100">
                      <td className="px-4 py-3" colSpan="6">
                        <p className="text-xs font-medium text-slate-700">Workflow stages</p>
                        <div className="mt-2 flex flex-wrap gap-2">
                          {Object.entries(upload.workflow.stage_statuses || {}).map(([stage, stageStatus]) => (
                            <span className="rounded-full bg-slate-100 px-2 py-1 text-xs text-slate-700" key={stage} title={upload.workflow.stage_reasons?.[stage]}>
                              {stage.replaceAll('_', ' ')}: {stageStatus.replaceAll('_', ' ')}
                            </span>
                          ))}
                        </div>
                        {Object.keys(upload.workflow.validation_results || {}).length > 0 && (
                          <p className="mt-2 text-xs text-slate-600">
                            Validation: {Object.entries(upload.workflow.validation_results)
                              .filter(([, value]) => typeof value === 'number')
                              .map(([name, value]) => `${name.replaceAll('_', ' ')} ${value}`)
                              .join(' · ')}
                          </p>
                        )}
                      </td>
                    </tr>
                  )}
                  {issues[upload.id] && (
                    <tr className="border-b border-slate-100">
                      <td className="px-4 py-3" colSpan="6">
                        {issues[upload.id].length ? (
                          <ul className="space-y-2">
                            {issues[upload.id].map((issue) => (
                              <li className="text-sm text-red-800" key={issue.id}>
                                {issue.issue_code}: {issue.message}
                              </li>
                            ))}
                          </ul>
                        ) : <span className="text-sm text-slate-500">No validation issues.</span>}
                      </td>
                    </tr>
                  )}
                </React.Fragment>
              ))}
              {uploads.length === 0 && (
                <tr><td className="px-4 py-6 text-center text-slate-500" colSpan="6">No uploads yet.</td></tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
