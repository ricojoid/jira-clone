import axios from 'axios';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || '/api';

const api = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Attach token to every request
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Handle 401 responses
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem('token');
      const isLoginRequest = error.config?.url?.includes('/auth/login');
      const isAuthPage = ['/login', '/register'].includes(window.location.pathname);
      if (!isLoginRequest && !isAuthPage) {
        window.location.href = '/login';
      }
    }
    return Promise.reject(error);
  }
);

// --- Auth ---
export const authApi = {
  register: (data) => api.post('/auth/register', data),
  login: (data) => api.post('/auth/login', data),
  getMe: () => api.get('/auth/me'),
  updateMe: (data) => api.put('/auth/me', data),
  changePassword: (data) => api.put('/auth/me/password', data),
};

// --- Projects ---
export const projectApi = {
  list: () => api.get('/projects'),
  get: (id) => api.get(`/projects/${id}`),
  create: (data) => api.post('/projects', data),
  update: (id, data) => api.put(`/projects/${id}`, data),
  delete: (id) => api.delete(`/projects/${id}`),
  listMembers: (id) => api.get(`/projects/${id}/members`),
  addMember: (id, data) => api.post(`/projects/${id}/members`, data),
  removeMember: (projectId, userId) => api.delete(`/projects/${projectId}/members/${userId}`),
};

// --- Boards ---
export const boardApi = {
  listByProject: (projectId) => api.get(`/boards/project/${projectId}`),
  get: (id) => api.get(`/boards/${id}`),
  addColumn: (boardId, data) => api.post(`/boards/${boardId}/columns`, data),
  deleteColumn: (columnId) => api.delete(`/boards/columns/${columnId}`),
};

// --- Sprints ---
export const sprintApi = {
  listByProject: (projectId) => api.get(`/sprints/project/${projectId}`),
  create: (data) => api.post('/sprints', data),
  update: (id, data) => api.put(`/sprints/${id}`, data),
  delete: (id) => api.delete(`/sprints/${id}`),
};

// --- Issues ---
export const issueApi = {
  listByProject: (projectId, params) => api.get(`/issues/project/${projectId}`, { params }),
  getBacklog: (projectId) => api.get(`/issues/backlog/${projectId}`),
  get: (id) => api.get(`/issues/${id}`),
  create: (data) => api.post('/issues', data),
  update: (id, data) => api.put(`/issues/${id}`, data),
  move: (id, data) => api.put(`/issues/${id}/move`, data),
  delete: (id) => api.delete(`/issues/${id}`),
  // Comments
  listComments: (issueId) => api.get(`/issues/${issueId}/comments`),
  addComment: (issueId, data) => api.post(`/issues/${issueId}/comments`, data),
  deleteComment: (commentId) => api.delete(`/issues/comments/${commentId}`),
  // Labels
  listLabels: (projectId) => api.get(`/issues/labels/project/${projectId}`),
  createLabel: (data) => api.post('/issues/labels', data),
  deleteLabel: (id) => api.delete(`/issues/labels/${id}`),
};

// --- Users ---
export const userApi = {
  list: () => api.get('/users'),
  uploadAvatar: (file) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post('/users/me/avatar', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },
};

// --- Super Admin ---
export const adminApi = {
  listUsers: () => api.get('/admin/users'),
  createUser: (data) => api.post('/admin/users', data),
  updateRole: (userId, role) => api.put(`/admin/users/${userId}/role`, { role }),
  resetPassword: (userId, new_password) => api.put(`/admin/users/${userId}/reset-password`, { new_password }),
  updateStatus: (userId, is_active) => api.put(`/admin/users/${userId}/status`, { is_active }),
  deleteUser: (userId) => api.delete(`/admin/users/${userId}`),
};

// --- Notifications ---
export const notificationApi = {
  list: (limit = 50) => api.get('/notifications', { params: { limit } }),
  getUnreadCount: () => api.get('/notifications/unread-count'),
  markAsRead: (id) => api.put(`/notifications/${id}/read`),
  markAllAsRead: () => api.put('/notifications/read-all'),
};

// --- Upload ---
export const uploadApi = {
  uploadFile: (file) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.post('/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },
};

export const getAttachmentUrl = (url) => {
  if (!url) return '';
  if (url.startsWith('http://') || url.startsWith('https://')) return url;
  const cleanPath = url.startsWith('/') ? url : `/${url}`;

  if (API_BASE_URL.startsWith('http://') || API_BASE_URL.startsWith('https://')) {
    const origin = API_BASE_URL.replace(/\/api\/?$/, '');
    return `${origin}${cleanPath}`;
  }

  return cleanPath;
};

export const getCleanFilename = (url) => {
  if (!url) return '';
  const rawName = url.split('/').pop() || '';
  try {
    const decoded = decodeURIComponent(rawName);
    return decoded.replace(/_[a-f0-9]{8}(\.[^.]+)$/i, '$1');
  } catch {
    return rawName.replace(/_[a-f0-9]{8}(\.[^.]+)$/i, '$1');
  }
};

export const momApi = {
  list: (params) => api.get('/moms', { params }),
  get: (id) => api.get(`/moms/${id}`),
  create: (data) => api.post('/moms', data),
  update: (id, data) => api.put(`/moms/${id}`, data),
  delete: (id) => api.delete(`/moms/${id}`),
};

export const agendaApi = {
  list: (params) => api.get('/agendas', { params }),
  get: (id) => api.get(`/agendas/${id}`),
  create: (data) => api.post('/agendas', data),
  update: (id, data) => api.put(`/agendas/${id}`, data),
  delete: (id) => api.delete(`/agendas/${id}`),
};

export const todoApi = {
  list: () => api.get('/todos'),
  create: (data) => api.post('/todos', data),
  update: (id, data) => api.patch(`/todos/${id}`, data),
  delete: (id) => api.delete(`/todos/${id}`),
};

export default api;

