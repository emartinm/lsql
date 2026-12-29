/**********************************************************
 * Copyright Enrique Martín Martín <emartinm@ucm.es> 2020 *
 **********************************************************/

function by_id(id) {
    return document.getElementById(id);
}

// Opens a Bootstrap modal window
function open_modal(id) {
    bootstrap.Modal.getOrCreateInstance(by_id(id)).show();
}

// CSRF token from the form
function csrf_token() {
    return document.querySelector('input[name="csrfmiddlewaretoken"]').value;
}

// The button of a collapsible table shows "-" when the table is visible and "+" when it is not.
// One listener for the whole page, so it also works with the tables received in the feedback
function update_table_button(event) {
    const button = document.querySelector(`[data-bs-toggle="collapse"][data-bs-target="#${event.target.id}"].table-toggle`);
    if (button) {
        const visible = event.type === 'shown.bs.collapse';
        button.textContent = visible ? '-' : '+';
        button.classList.toggle('btn-primary', !visible);
        button.classList.toggle('btn-secondary', visible);
    }
}
document.addEventListener('shown.bs.collapse', update_table_button);
document.addEventListener('hidden.bs.collapse', update_table_button);

// Shows a modal window with a title, a message and the notice of the new achievements (if any)
function show_modal(title, message, achievements) {
    by_id('modal_title').textContent = title;
    by_id('modal_message').textContent = message;
    by_id('achieve_sentence').innerHTML = achievements || '';
    open_modal('result_window');
    SqlEditor.highlight(); // New code in the feedback
}

// Shows a modal windows with a connection error message
function show_error_modal() {
    open_modal('error_window');
}

// Shows the 'solved' mark next to the problem title
function mark_solved(myJson) {
    if (myJson.verdict == "AC")
        by_id('check-icon')?.classList.remove('icon-hidden');
}

// Disables the form and shows the spinner
function update_page_submission_in_progress() {
    by_id('submit_button').disabled = true;
    SqlEditor.setReadOnly(sql_editor, true);
    by_id('spinner_submit').removeAttribute('hidden');
}

// Enables the form and hides the spinner
function update_page_submission_received() {
    by_id('submit_button').disabled = false;
    SqlEditor.setReadOnly(sql_editor, false);
    by_id('spinner_submit').setAttribute('hidden', '');
}

// Shows the feedback in page. If feedback is empty, hides the feedback area
function show_feedback(html) {
    if (html.length > 0) {
        by_id('results_box').hidden = false;
        by_id('feedback_content').innerHTML = html;
    } else {
        by_id('results_box').hidden = true;
    }
}

// Shows the DES feedback in the page. If DES feedback is empty, hides the area
function show_des_feedback(html) {
    if (html.length > 0) {
        by_id('des_box').hidden = false;
        by_id('des_content').innerHTML = html;
    } else {
        by_id('des_box').hidden = true;
    }
}

// Marks in the editor the fragment of SQL code that generates a problem if its position is provided
function mark_error_in_editor(myJson) {
    if (myJson.position) {
        SqlEditor.showError(sql_editor, myJson.position, myJson.feedback);
        by_id('feedback_line').hidden = false;
        by_id('feedback_line').textContent = myJson.position_msg;
    } else {
        SqlEditor.clearErrors(sql_editor);
        by_id('feedback_line').hidden = true;
    }
}

// When the window with the verdict closes, brings the feedback (below the editor) into view.
// If it does not fit in the window, its beginning is shown
function scroll_to_feedback(event) {
    if (event.target.id !== 'result_window' || (by_id('results_box').hidden && by_id('des_box').hidden)) {
        return;
    }
    const smooth = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    by_id('feedback').scrollIntoView({ behavior: smooth ? 'smooth' : 'auto', block: 'nearest' });
    by_id('feedback').focus({ preventScroll: true });
}
document.addEventListener('hidden.bs.modal', scroll_to_feedback);

// Submits the solution and receives and shows the verdict
function send_solution() {
    // Get endpoint from the form
    let endpoint = by_id('endpoint').value;
    update_page_submission_in_progress();

    var formData = new FormData();
    let code = SqlEditor.getCode(sql_editor);
    formData.append('code', code);

    const config = {
        method: 'POST',
        mode: 'same-origin', // no-cors, *cors, same-origin
        cache: 'no-cache', // *default, no-cache, reload, force-cache, only-if-cached
        credentials: 'same-origin', // include, *same-origin, omit
        headers: { 'X-CSRFToken': csrf_token() },
        redirect: 'follow', // manual, *follow, error
        referrerPolicy: 'same-origin', // no-referrer, *no-referrer-when-downgrade, origin, origin-when-cross-origin, same-origin, strict-origin, strict-origin-when-cross-origin, unsafe-url
        body: formData // body data type must match 'Content-Type' header
    };
    fetch(endpoint, config)
      .then(function(response) {
          if (response.ok) {
              return response.json(); // Returns a new Promise, that can be chained
          } else {
              throw response;
          }
      })
      .then(function(myJson) {
          console.log(myJson);
          mark_solved(myJson);
          show_feedback(myJson.feedback);
          show_des_feedback(myJson.des);
          mark_error_in_editor(myJson);
          hide_hint_message();
          show_modal(myJson.title, myJson.message, myJson.achievements);
          update_page_submission_received();
      }).catch(function(e) {
          console.log(e);
          show_error_modal();
          update_page_submission_received();
      });
}

// Loads the text of the uploaded file into the editor
function load_submission_code(event){
    var input = event.target;

    var reader = new FileReader();
    reader.onload = function(){
        SqlEditor.setCode(sql_editor, reader.result);
    };
    reader.readAsText(input.files[0]);
}

// disable the button if no more available hints
function disable_button_ask_hint(){
    by_id('button_ask_hint').disabled = true;
}

// Hides the bottom message of the hint modal window
function hide_hint_message(){
    by_id('msg_info').style.display = 'none';
}

// Sets the text of bottom message of the hint modal windows and makes it visible
function show_hint_message(msg){
    by_id('msg_info').style.display = '';
    by_id('msg_info').textContent = msg;
}

// Request the next hint and updates the hint modal window accordingly
function show_hint(){
    // Request Get JSON with the next hint information
    let hint_point = by_id('hint_url').value;

    const config = {
        method: 'POST',
        mode: 'same-origin', // no-cors, *cors, same-origin
        cache: 'no-cache', // *default, no-cache, reload, force-cache, only-if-cached
        credentials: 'same-origin', // include, *same-origin, omit
        headers: { 'X-CSRFToken': csrf_token() },
        redirect: 'follow', // manual, *follow, error
        referrerPolicy: 'same-origin' // no-referrer, *no-referrer-when-downgrade, origin, origin-when-cross-origin, same-origin, strict-origin, strict-origin-when-cross-origin, unsafe-url
    };

    fetch(hint_point, config)
        .then(function(response) {
            if (response.ok) {
                return response.json(); // Returns a new Promise, that can be chained
            } else {
                throw response;
            }
        })
        .then(function(myJson) {
            var hint = myJson['hint'];
            var msg = myJson['msg'];
            var more_hints = myJson['more_hints']
            console.log(myJson);

            if (hint.length > 0){
                by_id('info_hint').insertAdjacentHTML('beforeend', hint);
                hide_hint_message();
            }

            if (msg.length > 0){
               show_hint_message(msg);
            } else {
                hide_hint_message();
            }

            if (!more_hints){
                show_hint_message(msg);
                disable_button_ask_hint();
            }
            SqlEditor.highlight(); // Code in the new hint
        });
}
