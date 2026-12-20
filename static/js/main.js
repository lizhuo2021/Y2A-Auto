// 主JavaScript文件
(function installCsrfFetchGuard() {
    const originalFetch = window.fetch;
    window.fetch = function(input, init) {
        const options = init ? Object.assign({}, init) : {};
        const method = String(options.method || (input && input.method) || 'GET').toUpperCase();
        if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
            const tokenNode = document.querySelector('meta[name="csrf-token"]');
            const token = tokenNode && tokenNode.getAttribute('content');
            if (token) {
                const headers = new Headers(options.headers || (input && input.headers) || {});
                if (!headers.has('X-CSRF-Token')) headers.set('X-CSRF-Token', token);
                options.headers = headers;
            }
        }
        return originalFetch.call(this, input, options);
    };
})();

document.addEventListener('DOMContentLoaded', function() {
    const csrfMeta = document.querySelector('meta[name="csrf-token"]');
    const csrfValue = csrfMeta && csrfMeta.getAttribute('content');
    if (csrfValue) {
        document.querySelectorAll('form[method="post"], form[method="POST"]').forEach(function(form) {
            if (!form.querySelector('input[name="csrf_token"]')) {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'csrf_token';
                input.value = csrfValue;
                form.appendChild(input);
            }
        });
    }

    console.log('Y2A-Auto 已加载');

    // --- 设置页面的密码保护逻辑 ---
    const settingsForm = document.querySelector('form[method="post"][enctype="multipart/form-data"]');
    if (settingsForm) {
        const newPassword = document.getElementById('new_password');
        const confirmPassword = document.getElementById('confirm_password');
        const passwordError = document.getElementById('password-match-error');
        const passwordProtectionEnabled = document.getElementById('password_protection_enabled');
        const passwordFields = document.getElementById('password-fields');

        if (passwordProtectionEnabled) {
            function togglePasswordFields() {
                if (passwordProtectionEnabled.checked) {
                    passwordFields.style.display = 'block';
                } else {
                    passwordFields.style.display = 'none';
                }
            }

            // Initial state
            togglePasswordFields();
            passwordProtectionEnabled.addEventListener('change', togglePasswordFields);
        }

        settingsForm.addEventListener('submit', function(event) {
            // 仅在启用密码保护时才校验密码匹配
            if (passwordProtectionEnabled && passwordProtectionEnabled.checked &&
                newPassword && confirmPassword && newPassword.value !== confirmPassword.value) {
                event.preventDefault(); // 阻止表单提交
                if (passwordError) {
                    passwordError.classList.remove('d-none');
                }
            } else {
                if (passwordError) {
                    passwordError.classList.add('d-none');
                }
            }
        });
    }


    // --- 设置页面的日志清理按钮逻辑 ---
    // 绑定手动日志清理按钮
    const manualCleanupBtn = document.getElementById('manual-cleanup-btn');
    const logCleanupHoursField = document.getElementById('log-cleanup-hours');
    const cleanupHoursHidden = document.getElementById('cleanup-hours-input');
    if(manualCleanupBtn) {
        manualCleanupBtn.addEventListener('click', function() {
            // 使用当前输入的小时数（若存在）
            if (logCleanupHoursField && cleanupHoursHidden) {
                const hours = parseInt(logCleanupHoursField.value, 10);
                if (!isNaN(hours) && hours > 0) {
                    cleanupHoursHidden.value = hours;
                }
            }
            const confirmMsg = `确定要手动清理旧日志吗？将删除 ${cleanupHoursHidden ? cleanupHoursHidden.value : ''} 小时前的日志文件。`;
            if (confirm(confirmMsg)) {
                const form = document.getElementById('cleanup-form');
                if (form) form.submit();
            }
        });
    }

    // 绑定立即清空日志按钮
    const clearLogsBtn = document.getElementById('clear-logs-btn');
    const confirmClearBtn = document.getElementById('confirm-clear-btn');
    const cancelClearBtn = document.getElementById('cancel-clear-btn');
    const clearWarning = document.getElementById('clear-warning');

    if (clearLogsBtn) {
        clearLogsBtn.addEventListener('click', function() {
            clearLogsBtn.classList.add('d-none');
            confirmClearBtn.classList.remove('d-none');
            cancelClearBtn.classList.remove('d-none');
            clearWarning.classList.remove('d-none');
        });
    }

    if (cancelClearBtn) {
        cancelClearBtn.addEventListener('click', function() {
            clearLogsBtn.classList.remove('d-none');
            confirmClearBtn.classList.add('d-none');
            cancelClearBtn.classList.add('d-none');
            clearWarning.classList.add('d-none');
        });
    }
    
    if (confirmClearBtn) {
        confirmClearBtn.addEventListener('click', function() {
             document.getElementById('clear-form').submit();
        });
    }

    // --- 设置页面的下载内容清理按钮逻辑 ---
    // 绑定手动下载内容清理按钮
    const manualDownloadCleanupBtn = document.getElementById('manual-download-cleanup-btn');
    const downloadCleanupHoursField = document.getElementById('download-cleanup-hours');
    const downloadCleanupHoursHidden = document.getElementById('download-cleanup-hours-input');
    if(manualDownloadCleanupBtn) {
        manualDownloadCleanupBtn.addEventListener('click', function() {
            // 使用当前输入的小时数（若存在）
            if (downloadCleanupHoursField && downloadCleanupHoursHidden) {
                const hours = parseInt(downloadCleanupHoursField.value, 10);
                if (!isNaN(hours) && hours > 0) {
                    downloadCleanupHoursHidden.value = hours;
                }
            }
            const confirmMsg = `确定要手动清理旧的下载内容吗？将删除 ${downloadCleanupHoursHidden ? downloadCleanupHoursHidden.value : ''} 小时前的下载文件和目录。`;
            if (confirm(confirmMsg)) {
                const form = document.getElementById('download-cleanup-form');
                if (form) form.submit();
            }
        });
    }
}); 
// --- 全局通知：macOS 式右上角横幅（整个 Y2A 统一，样式见 style.css） ---
(function installGlobalToasts() {
    const META = {
        success: { title: '成功', icon: 'bi-check-lg', duration: 3000 },
        danger: { title: '出错了', icon: 'bi-exclamation-lg', duration: 5000 },
        warning: { title: '注意', icon: 'bi-exclamation-triangle-fill', duration: 5000 },
        info: { title: '提示', icon: 'bi-info-lg', duration: 4000 },
    };
    const normalizeType = (type) => {
        const t = String(type || 'info').toLowerCase();
        if (t === 'error') return 'danger';
        return t in META ? t : 'info';
    };
    function toastBox() {
        let box = document.getElementById('y2aToasts');
        if (!box) {
            box = document.createElement('div');
            box.id = 'y2aToasts';
            box.className = 'y2a-toasts';
            box.setAttribute('aria-live', 'polite');
            document.body.appendChild(box);
        }
        return box;
    }
    window.showToast = function (message, type) {
        const kind = normalizeType(type);
        const meta = META[kind];
        const toast = document.createElement('div');
        toast.className = 'y2a-toast y2a-toast-' + kind;
        toast.setAttribute('role', kind === 'danger' ? 'alert' : 'status');
        toast.innerHTML = '<span class="y2a-toast-icon"><i class="bi ' + meta.icon + '"></i></span>'
            + '<span class="y2a-toast-main">'
            + '<span class="y2a-toast-title">' + meta.title + '</span>'
            + '<span class="y2a-toast-body d-block"></span></span>'
            + '<button type="button" class="y2a-toast-close" aria-label="关闭通知">'
            + '<i class="bi bi-x-lg"></i></button>';
        toast.querySelector('.y2a-toast-body').textContent = String(message ?? '');
        let timer = null;
        const dismiss = () => {
            if (toast.classList.contains('leaving')) return;
            clearTimeout(timer);
            toast.classList.add('leaving');
            setTimeout(() => toast.remove(), 320);
        };
        toast.querySelector('.y2a-toast-close').addEventListener('click', dismiss);
        toastBox().appendChild(toast);
        timer = setTimeout(dismiss, meta.duration);
    };
    // 兼容旧调用签名 showAlert(type, message)（监控页等）
    window.showAlert = function (type, message) {
        window.showToast(message, type);
    };
    // Flask flash 消息（base.html 以 JSON 注入）改走横幅，不再顶部占位
    document.addEventListener('DOMContentLoaded', function () {
        const node = document.getElementById('y2aFlashMessages');
        if (!node) return;
        try {
            JSON.parse(node.textContent || '[]').forEach(function (entry) {
                // Flask flash 为 [category, message] 二元组
                if (Array.isArray(entry)) window.showToast(entry[1], entry[0]);
                else window.showToast(entry.message, entry.category);
            });
        } catch (e) { /* flash 解析失败不阻断页面 */ }
        node.remove();
    });
})();
