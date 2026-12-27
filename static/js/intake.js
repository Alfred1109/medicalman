(() => {
    const directory = document.getElementById('metric-directory');
    const narrow = matchMedia('(max-width: 760px)');
    const fit = () => { directory.open = !narrow.matches; };
    fit();
    narrow.addEventListener('change', fit);
    directory.addEventListener('keydown', event => {
        if (narrow.matches && event.key === 'Escape') {
            directory.open = false;
            directory.querySelector('summary').focus();
        }
    });
    document.getElementById('edit-error')?.focus();
    const form = document.getElementById('intake-form');
    if (!form) return;
    const file = document.getElementById('file');
    const preview = document.getElementById('preview');
    const output = document.getElementById('intake-preview');
    const status = document.getElementById('intake-status');
    let controller;
    let committing = false;
    function clear() {
        controller?.abort();
        output.replaceChildren();
        output.removeAttribute('aria-busy');
        preview.disabled = !file.files.length;
        status.textContent = '';
    }
    file.addEventListener('change', clear);
    output.addEventListener('click', event => {
        if (event.target.matches('[data-reselect]')) {
            file.value = '';
            clear();
            file.focus();
        }
    });
    preview.addEventListener('click', async () => {
        clear();
        if (!form.reportValidity()) return;
        controller = new AbortController();
        const {signal} = controller;
        preview.disabled = true;
        output.setAttribute('aria-busy', 'true');
        status.textContent = '正在校验文件…';
        try {
            const response = await fetch(form.dataset.preview, {
                method: 'POST', body: new FormData(form), signal, redirect: 'error'
            });
            if (response.headers.get('X-Intake-Preview') !== '1') {
                status.textContent = response.status === 413 ? '文件过大，请选择 8 MB 以内的文件。' :
                    '校验未完成，请刷新页面并确认登录权限。';
                return;
            }
            const html = await response.text();
            if (signal.aborted) return;
            output.innerHTML = html;
            status.textContent = '';
            output.focus({preventScroll: true});
            output.scrollIntoView({block: 'nearest'});
        } catch (error) {
            if (!signal.aborted) status.textContent = '校验未完成，请检查连接后重试。';
        } finally {
            if (!signal.aborted) {
                output.removeAttribute('aria-busy');
                preview.disabled = false;
            }
        }
    });
    form.addEventListener('submit', event => {
        const confirm = output.querySelector('#confirm');
        if (!confirm || event.submitter !== confirm || committing) {
            event.preventDefault();
            return;
        }
        committing = true;
        confirm.disabled = true;
        preview.disabled = true;
        status.textContent = '正在提交，请勿关闭页面…';
    });
    clear();
    window.addEventListener('pageshow', event => {
        if (!event.persisted) return;
        committing = false;
        clear();
    });
})();
