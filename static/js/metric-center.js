(() => {
    const directory = document.getElementById('metric-directory');
    const search = document.getElementById('metric-search');
    const form = document.getElementById('quality-form');
    const status = document.getElementById('quality-progress');
    const button = form.querySelector('button');
    const links = Array.from(directory.querySelectorAll('a'));
    const narrow = matchMedia('(max-width: 760px)');
    const fit = () => { directory.open = !narrow.matches; };
    fit();
    narrow.addEventListener('change', fit);
    search.parentElement.hidden = false;
    function filter() {
        const term = search.value.trim().toLowerCase();
        let count = 0;
        let group;
        for (const child of directory.querySelector('nav').children) {
            if (child.matches('h2')) {
                group = child;
                group.hidden = true;
            } else {
                child.hidden = ![child.textContent, child.dataset.source, group.textContent]
                    .some(text => text.toLowerCase().includes(term));
                if (!child.hidden) {
                    group.hidden = false;
                    count++;
                }
            }
        }
        document.getElementById('metric-empty').hidden = count !== 0;
    }
    search.addEventListener('input', filter);
    directory.addEventListener('keydown', e => {
        if (e.key === 'Escape' && !search.value && narrow.matches) {
            directory.open = false;
            directory.querySelector('summary').focus();
        }
        if (e.key === 'Enter' && e.target === search) {
            const matches = links.filter(link => !link.hidden);
            if (matches.length === 1) matches[0].click();
        }
    });
    function syncDates() {
        for (const link of [...links, ...document.querySelectorAll('.source-link')]) {
            const url = new URL(link.href);
            for (const key of ['start_date', 'end_date']) {
                const value = form.elements[key].value;
                if (value) url.searchParams.set(key, value);
                else url.searchParams.delete(key);
            }
            link.href = url.href;
        }
    }
    const initial = status.textContent;
    function onEdit() {
        syncDates();
        const dirty = Array.from(form.querySelectorAll('input[type=date]')).some(el => el.value !== el.defaultValue);
        for (const node of document.querySelectorAll('#quality-result, #quality-error')) node.hidden = dirty;
        status.textContent = dirty ? '日期已修改，请重新核查。' : initial;
    }
    form.addEventListener('input', onEdit);
    form.addEventListener('submit', () => {
        button.disabled = true;
        status.textContent = '正在核查所选期间…';
    });
    window.addEventListener('pageshow', () => {
        button.disabled = false;
        filter();
        onEdit();
    });
})();
