window.loadGoalsModal = async function(modalBody) {
    modalBody.innerHTML = '<p style="color: var(--text-muted);">Fetching goals...</p>';
    try {
        const response = await fetch('/api/goals/all');
        const result = await response.json();
        
        let html = '<div style="display: flex; gap: 24px; flex-direction: column;">';
        
        // 1. Add Goal Form & Clear All
        html += `
            <div style="background: var(--tint-1); padding: 16px; border-radius: 12px; border: 1px solid var(--card-border); display: flex; flex-direction: column; gap: 16px;">
                <div style="display: flex; gap: 12px;">
                    <input type="text" id="new-goal-id" autocomplete="off" aria-label="Goal ID" style="width: 120px; background: var(--bg-color); border: 1px solid var(--card-border); color: var(--text-main); padding: 10px; border-radius: 8px; font-family: monospace;">
                    <input type="text" id="new-goal-text" placeholder="Add a new goal..." style="flex: 1; background: var(--bg-color); border: 1px solid var(--card-border); color: var(--text-main); padding: 10px; border-radius: 8px;">
                    <button onclick="addNewGoal()" style="background: var(--accent); color: var(--on-accent); border: none; padding: 10px 20px; border-radius: 8px; font-weight: bold; cursor: pointer;">Add</button>
                </div>
                <div style="display: flex; gap: 12px; align-self: flex-end;">
                    <button onclick="clearFinishedGoals()" style="background: color-mix(in srgb, var(--accent) 12%, transparent); border: 1px solid color-mix(in srgb, var(--accent) 30%, transparent); color: var(--accent); padding: 10px; border-radius: 8px; cursor: pointer; font-weight: 600;">Clear finished goals</button>
                    <button onclick="clearData('goals')" style="background: rgba(239, 68, 68, 0.1); border: 1px solid var(--accent-red); color: var(--accent-red); padding: 10px; border-radius: 8px; cursor: pointer; font-weight: 600;">Clear All Goals</button>
                </div>
            </div>
        `;

        // 2. Goals List — this week's goals first, then a Backlog subheading for carried-over ones
        html += `<div style="display: flex; flex-direction: column; gap: 12px;">`;
        const backlogStart = result.data.findIndex(g => g.backlog);
        result.data.forEach((goal, i) => {
            if (i === backlogStart) {
                html += `<h4 style="margin: 12px 0 0; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text-muted);">Backlog</h4>`;
            }
            html += `
                <div style="display: flex; align-items: center; justify-content: space-between; background: var(--tint-1); padding: 12px 16px; border-radius: 12px; border: 1px solid var(--card-border);">
                    <div style="display: flex; align-items: center; gap: 12px; cursor: pointer;" onclick="toggleGoalStatus(${window.jsArg(goal.id)}, ${!goal.completed})">
                        <div style="width: 20px; height: 20px; border: 2px solid ${goal.completed ? 'var(--accent-teal)' : 'var(--card-border)'}; border-radius: 4px; background: ${goal.completed ? 'var(--accent-teal)' : 'transparent'}; display: flex; align-items: center; justify-content: center;">
                            ${goal.completed ? window.icon('check', { size: 14, strokeWidth: 4 }) : ''}
                        </div>
                        <span style="${goal.completed ? 'color: var(--text-muted); text-decoration: line-through;' : 'font-weight: 500;'}">${window.esc(goal.text)}</span>
                    </div>
                    <button onclick="deleteGoal(${window.jsArg(goal.id)})" aria-label="Delete goal" style="background: transparent; border: none; color: var(--text-muted); cursor: pointer; font-size: 1.2rem;">${window.icon('x', { size: 16 })}</button>
                </div>
            `;
        });
        html += '</div></div>';
        modalBody.innerHTML = html;
        window.prefillNextId('weekly_goals', 'new-goal-id');

        // Wire up Enter key on the input — press Enter to add a goal
        const inputEl = document.getElementById('new-goal-text');
        if (inputEl) {
            inputEl.addEventListener('keydown', function(e) {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    window.addNewGoal();
                }
            });
        }
        
    } catch (error) {
        modalBody.innerHTML = `<p style="color: var(--accent-red);">Error loading goals.</p>`;
    }
};

window.addNewGoal = async function() {
    const text = document.getElementById('new-goal-text').value;
    const id = document.getElementById('new-goal-id').value.trim();
    if (!text) return;
    try {
        const response = await fetch('/api/goals', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ id: id || undefined, text: text })
        });
        if (!response.ok) { alert(await window.apiError(response, 'Could not add goal')); return; }
        if (response.ok) {
            await window.loadGoalsModal(document.getElementById('modal-body'));
            if (window.refreshGoalsSnapshot) window.refreshGoalsSnapshot();
            // Restore focus so the user can keep typing without clicking
            const inputEl = document.getElementById('new-goal-text');
            if (inputEl) inputEl.focus();
        }
    } catch (e) { alert("Error adding goal"); }
};

window.toggleGoalStatus = async function(id, completed) {
    try {
        const response = await fetch(`/api/goals/${id}`, {
            method: 'PATCH',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ completed: completed ? 1 : 0 })
        });
        if (response.ok) {
            window.loadGoalsModal(document.getElementById('modal-body'));
            if (window.refreshGoalsSnapshot) window.refreshGoalsSnapshot();
        }
    } catch (e) { alert("Error updating goal"); }
};

window.clearFinishedGoals = async function() {
    if (!confirm('Clear finished goals? Unfinished goals will move to the backlog.')) return;
    try {
        const response = await fetch('/api/goals/clear-finished', { method: 'POST' });
        if (response.ok) {
            window.loadGoalsModal(document.getElementById('modal-body'));
            if (window.refreshGoalsSnapshot) window.refreshGoalsSnapshot();
        }
    } catch (e) { alert("Error clearing finished goals"); }
};

window.deleteGoal = async function(id) {
    if (!confirm("Delete this goal?")) return;
    try {
        const response = await fetch(`/api/goals/${id}`, { method: 'DELETE' });
        if (response.ok) {
            window.loadGoalsModal(document.getElementById('modal-body'));
            if (window.refreshGoalsSnapshot) window.refreshGoalsSnapshot();
        }
    } catch (e) { alert("Error deleting goal"); }
};
